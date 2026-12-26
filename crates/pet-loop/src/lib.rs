//! The turn loop: one submitted task, from model stream to verified terminal.
//!
//! Ordering rules the turn loop implements:
//! - a cancelled turn never reaches a model call (the token is checked before
//!   every `provider.stream` and the provider refuses too);
//! - the side-effect barrier is real: `intent`/`authorized`/`started` are durable
//!   *and published* before the tool runs;
//! - leaving the tool cycle has exactly four exits (verified completion, explicit
//!   failure, user cancel, budget trigger) and only the non-cancel exits pass
//!   through the bounded finalization phase;
//! - a turn is never completed on the model's word: completion needs a
//!   `verification_evidence` event produced by an independent process;
//! - a verdict that did not pass is a finding the model can act on: it is written back
//!   into the same turn as a follow-up user intent, the model answers again, and the
//!   verifier runs again — at most three times, each attempt keeping its own evidence,
//!   and never after a cancel, a refused approval, an unknown outcome or a budget
//!   trigger;
//! - a budget trigger stops the *model*, not the verdict: when the submission declared
//!   a verification, the turn runs it once and lets the result decide, because a
//!   resource running out is not evidence that the work on disk is wrong;
//! - a compaction cut is a durable fact: the round that had to make one writes a
//!   `context_compaction` record (summary blob, folded range, the epoch it replaced)
//!   before the request that relies on it, and every later round, turn and restart
//!   reads that record instead of deriving a summary of its own.

mod attachments;
mod brokers;
mod budget;
pub mod environment;
pub mod evidence;
pub mod hooks;
pub mod idle;
pub mod parallel;
pub mod progress;
mod prompt;
pub mod readout;
pub mod reconcile;
pub mod recovery;
pub mod retry;
mod runner;
pub mod snapshot;
mod suffix;
pub mod tool_contract;
pub mod usage;
pub mod verify;

use std::sync::Arc;

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

pub use attachments::{
    AttachmentKind, ImageReport, TurnAttachment, IMAGE_TOKEN_ESTIMATE, MAX_ATTACHMENT_BYTES,
    MAX_IMAGES_PER_TURN,
};
pub use brokers::{
    ApprovalBroker, ApprovalDecision, ApprovalDelegation, ApprovalReply, ApprovalRequest,
    QuestionBroker, QuestionReply, QuestionRequest, RefusingBroker, ScriptedBroker,
    ScriptedQuestionBroker, SharedSteering, SteeringInput, SteeringQueue, SteeringReceipt,
    SteeringStatus, UnavailableBroker,
};
pub use budget::{
    decide_budget_top_up, BudgetConfig, BudgetTopUpAsk, BudgetTopUpGrant, BudgetTopUpRefusal,
    StoppedRound, BUDGET_TOP_UP_LIMIT, BUDGET_TOP_UP_MAX_REQUESTS, BUDGET_TOP_UP_MAX_WALL_CLOCK_MS,
    BUDGET_TOP_UP_REQUESTED_BY, BUDGET_TOP_UP_REQUESTS, BUDGET_TOP_UP_WALL_CLOCK_MS,
    DEFAULT_MAX_WALL_CLOCK_MS,
};
pub use hooks::{
    HookContext, HookDecision, HookError, HookFailure, HookFault, HookPayload, HookPoint,
    HookPolicy, HookRegistry, HookRun, HookVerdict, LoopHook, OnFailure, StepCeilingGuard,
    BUILTIN_STEP_CEILING, LOOP_POINTS,
};
pub use idle::StreamIdlePolicy;
pub use prompt::{
    base_system_prompt, SystemLayer, BASE_PROMPT_VERSION, BASE_PROTOCOL_MARKER,
    CALLER_RULES_MARKER, CAPABILITY_SNAPSHOT_MARKER, DIMINISHING_RETURNS_GUIDANCE,
    HOST_RULES_MARKER, MEMORY_MARKER, SYSTEM_LAYER_ORDER,
};
pub use readout::TurnBudgetReading;
pub use reconcile::{
    reconcile_operation, reconcile_with_evidence, remaining_unknown, EvidenceReconcileOutcome,
    ReconcileError, ReconcileOutcome, ReconcileRequest,
};
pub use recovery::{owner_can_attest, recover, RecoveryOutcome, TurnSettlement};
pub use retry::RetryBackoff;
pub use runner::interrupted::InterruptedUsage;
pub use runner::refresh_application_request;
pub use runner::{
    baseline_path_identity, effect_needs_approval, file_observation_recovery_runs,
    forget_file_observation_recovery_for_tests, target_is_known, version_state_name, BaselineState,
    ContextMemory, FishReviewPort, FishReviewRequest, HostExecObservation,
    HostVerificationObservation, LivePolicy, PathBaseline, PlanSource, RequestIntent,
    RequestObserver, ReviewerStanding, RuntimeSnapshotSource, SessionCompaction,
    SessionCompactionRecord, TurnRunner, CONTEXT_MEMORY_SESSIONS, NEXT_SHRINK_PERCENTS,
    TOOL_CATALOG_LINE_CHARS,
};
pub use snapshot::{
    registry_revision, snapshot_digest, CapabilityFact, EffectiveRuntimeSnapshot, RuntimeInputs,
    TurnFacts, WithheldTool, SNAPSHOT_SCHEMA_VERSION,
};
pub(crate) use suffix::suffix;
pub use usage::{
    missing_usage_requests, unanswered_requests, usage_rollup, CacheObservation, RequestAnswer,
    RequestKind, RequestUsageRecord, UsageEstimate, USAGE_ESTIMATOR_VERSION,
};
pub use verify::{
    ArtifactVerifier, ProcessVerifier, DEFAULT_VERIFIER_TIMEOUT_MS, MAX_VERIFIER_TIMEOUT_MS,
    MIN_VERIFIER_TIMEOUT_MS, VERIFIER_TIMEOUT_ENV,
};

use pet_kernel::canonical::{canonicalize, payload_digest};
use pet_kernel::event::{
    EventEnvelope, IntentKind, ReasonCode, SourceKind, TerminalState, Verdict,
};
use pet_kernel::ports::{AcceptanceReceipt, PermissionMode, VerifySpec};
use pet_kernel::{CancelToken, Identity};
use pet_store::{Store, StoreError};

/// The ceiling on any `reasonCodes[].detail` (`contracts/events.schema.json`, 1024
/// characters), so an explanation built out of a longer record is cut here rather
/// than refused at write time.
const REASON_DETAIL_LIMIT: usize = 1024;

/// How much of a command's recorded output one follow-up quotes, in characters.
///
/// The verifier records up to 1 200 characters per stream (see
/// `verify::CAPTURE_CHARS`); this is the share of the 2 KiB feedback that goes to the
/// command's own words. It is bounded here as well as there because the feedback also
/// has to carry the header, the other failing checks and the instruction, and a quote
/// that pushes those out would trade one blindness for another.
///
/// What fills the budget is chosen by what the lines *say*, not by where they sit: see
/// [`failure_focused_quote`].
const CAPTURE_QUOTE_LIMIT: usize = 900;

/// The words a check uses when it says something did not pass.
///
/// Matched case-insensitively and as substrings, because that is how the toolchains
/// spell it: `fail` covers `FAIL`, `FAILED`, `failing` and `failures:`, which is what
/// `cargo test`, `pytest` and `latexmk` print; `error:` covers the way an interpreter
/// names the cause it refused to run with (`ImportError:`, `ModuleNotFoundError:`,
/// `_pytest.config.exceptions.UsageError:`); and `traceback (most recent call last)` is
/// the line that tells such a stack from ordinary output, including the exceptions that
/// are not called `…Error` (`SystemExit`, `KeyboardInterrupt`). Each entry has to be a
/// phrase a passing line does not carry — `fail` cannot appear inside `PASS`, `missing`
/// names an absent artifact rather than a present one, and `errors: 0` does not match
/// `error:` because the colon has to follow the word.
const FAILURE_MARKERS: &[&str] = &[
    "fail",
    "missing",
    "not answered",
    "error:",
    "traceback (most recent call last)",
    "未通过",
];

#[derive(Clone, Debug)]
pub struct LoopConfig {
    pub provider_id: String,
    pub model_id: String,
    /// The role this turn runs as, when the caller has a role directory (F3/F4 role children).
    ///
    /// Empty is a fact, not a default role: the top-level agent is not one of the configured
    /// roles, so its requests carry no role name. The name is only ever *stated* by the layer
    /// that resolved the role — the harness's role spawn — and never inferred from a model id
    /// or a system prompt, because a guess here would put two different runners in one cache
    /// domain or one runner in two (CACHE Task 1).
    pub role_id: String,
    /// The connection this process's requests go out on (`conn:…`), when the caller has one.
    ///
    /// Part of the cache identity (CACHE review P2-1 `endpoint-identity-gap`): one adapter can
    /// serve two deployments, and a connection is one credential plus one endpoint. Stated by
    /// whoever resolved the endpoint — the launch flags, a role's directory entry, a child's
    /// frozen snapshot — and never inferred from a model id or a prompt, for the same reason
    /// `role_id` is not. Empty means this process has no connection to name (a scripted provider,
    /// a bare runner), which is a fact and not a default name.
    pub connection_id: String,
    /// The endpoint those requests really go to, **normalized** by the layer that resolved it:
    /// `scheme://host[:port]/path`, no userinfo, no query, no fragment.
    ///
    /// The loop does not parse URLs; it books what the resolver normalized, so the identity the
    /// usage row states and the domain the endpoint really serves cannot drift apart.
    pub endpoint: String,
    /// Digest over that endpoint including its query, when the resolver computed one.
    pub endpoint_digest: String,
    pub system_prompt: String,
    /// The caller's own ceiling for **one answer**, when it set one.
    ///
    /// The ceiling that reaches the request is not this number: it is
    /// `min(this, the model's declared maxOutputTokens, what is left of the
    /// declared context window after the prompt)`, computed per request in
    /// the runner's `request_output_tokens`. There is no default here on
    /// purpose — a ceiling nobody stated is the model's declared one, not 512 and
    /// not 1 024.
    pub max_output_tokens: Option<u64>,
    pub budget: BudgetConfig,
    /// Warning-first shape guard for repeated read-only calls, no-progress stalls and
    /// per-class failure streaks (`crate::progress`). Configurable so tests and embedders
    /// can inject small thresholds; defaults warn at 3/5/8, 12/24 and 3/6/9 and configure
    /// no hard stop (`max_repeats`, `max_stall_steps`, `max_consecutive_failures` are 0).
    pub progress: progress::ProgressLimits,
    /// Proactive fold trigger as a fraction of the declared window in permille
    /// (`ContextBudget::threshold_permille`). 0 keeps the pet-context default (800).
    pub context_threshold_permille: u32,
    pub turn_checkpoints: bool,
    pub resource_budget: bool,
    pub request_limit_explicit: bool,
    pub wall_clock_explicit: bool,
    /// The provider in this runner charges a budget **before** dispatch, so it can refuse a
    /// request that then never leaves the process.
    ///
    /// Set by whoever installs such a wrapper (the harness's parent, child and goal
    /// runners). A refusal like that is not a model call: nothing was sent, so nothing was
    /// billed and there is no usage to book — and the count the user reads is the number of
    /// requests that were really made. Left `false` everywhere else, including every runner
    /// that talks to an endpoint directly: for those, a failed request *is* a request the
    /// endpoint saw, and it is booked the way it always was.
    pub provider_refuses_before_dispatch: bool,
    pub mode: PermissionMode,
    pub interactive: bool,
    pub ui_available: bool,
    pub source_kind: SourceKind,
    pub max_repair_attempts: u32,
    /// How many expensive automatic verification follow-ups one turn may issue after a
    /// failed verifier verdict.
    ///
    /// This limits only the automatic "hand the finding back and ask again" loop, not a
    /// turn's ordinary model rounds: a normal turn still runs until the model finishes, the
    /// user cancels, or a real bound fires. The default is
    /// [`DEFAULT_VERIFICATION_FOLLOW_UP_LIMIT`] (`3`); a caller that needs a different
    /// explicit budget sets it here, and the inline refusal and hook facts read the same
    /// configured value.
    pub verification_follow_up_limit: u32,
    /// Idle grace for the closing wait over this turn's non-detached children, in
    /// milliseconds. Reset by every observable progress signal; the parent's explicit wall
    /// clock (when stated) caps it. Default [`DEFAULT_CHILD_CLOSE_IDLE_MS`].
    pub child_close_idle_ms: u64,
    /// How long an `ask` waits for an answer before it is recorded as `expired`.
    /// This is a human-approval TTL (an unanswered approval is denied), not a model request
    /// timeout. Configurable because the expiry path is otherwise a two-minute test; the
    /// build default is [`USER_DECISION_TIMEOUT_MS`], shared with the question window because
    /// both wait on a person.
    pub approval_timeout_ms: u64,
    /// How long a question to the person waits before the turn takes its declared default.
    ///
    /// A question is not an approval, and its clock is a different one: an approval that
    /// nobody answers fails the operation closed, while a question that nobody answers is
    /// answered by the turn's own declared default. Both are bounded — a turn must never be
    /// left waiting on a person who is not coming back — and this is the question's bound.
    /// This is a human-decision TTL (the turn takes its declared default answer), not a model
    /// request timeout. Configurable because the expiry path is otherwise a two-minute test;
    /// the build default is [`USER_DECISION_TIMEOUT_MS`], the same window an approval waits in.
    pub question_timeout_ms: u64,
    /// The ceiling on **one** model request, in wall-clock milliseconds, when one was
    /// configured explicitly.
    ///
    /// The build default is [`MODEL_REQUEST_TIMEOUT_MS`] (`0`): no per-request absolute
    /// deadline. A request is bounded by the explicit turn wall clock (when the caller
    /// stated one) plus the stream-idle watchdog, which resets on every valid chunk; a
    /// healthy stream that keeps producing output is therefore never cut off at a fixed
    /// whole-request duration. When configured (`> 0`), every model request gets
    /// `min(this, what is left of the turn's wall clock)` and a fired deadline names
    /// which bound it was.
    pub request_timeout_ms: u64,
    /// Whether the stream-idle watchdog runs. **On by default**: the watchdog bounds a
    /// connection that stops speaking (300 s per phase, reset by every valid chunk, with a
    /// 30 s mid-stream grace) instead of an absolute per-request timeout.
    pub stream_idle_enabled: bool,
    /// How long a provider stream may say **nothing** before the turn stops
    /// waiting — per silence phase, never one number (`crates/pet-loop/src/idle.rs`).
    ///
    /// The deadline above bounds how much *time* one request may cost; this bounds
    /// how long it may be *silent*. The two are different bounds because the failures
    /// are different: a slow answer spends the deadline, while a connection that
    /// opens and then neither speaks nor closes spends nothing and still hangs the
    /// turn. A policy of all zeros is exactly the pre-watchdog behaviour.
    pub stream_idle: StreamIdlePolicy,
    /// Backoff between the turn loop's own transient retries (a pre-output silent stream
    /// that is re-asked, and other transient recovery requests). Defaults to the reference
    /// 500 ms → 10 s exponential policy with ±10 % jitter; tests inject small values here
    /// instead of sleeping through production waits.
    pub retry_backoff: RetryBackoff,
    /// Whether one reply's contiguous read-only calls may be dispatched together (P1-9).
    ///
    /// **On by default**: a **contiguous run** of calls whose descriptors each declare
    /// `read_only && concurrent_safe` and which pass [`crate::parallel::batchable`] reach
    /// the execute point together. Setting `false` restores the serial behaviour: every
    /// call of a reply is prepared, authorized, executed and recorded before the next one
    /// starts. Three things stay the same in both modes: every call writes its own
    /// `tool_call`, permission decision and `tool_result`; records within a call stay in
    /// order; and a writer never shares a batch with anything.
    pub parallel_read_only: bool,
    /// Whether each request states where this process is running — the working directory, the
    /// branch, the last commit and how many files are staged, unstaged and untracked (P2-3,
    /// `docs/design/FEIYU-T0-AGENT-DESIGN.md` §2.6.3). See [`environment`].
    ///
    /// **On by default**: this flag decides no concurrency, no permission and no side effect.
    /// It probes on first use and after a potentially mutating round. The assembler appends the
    /// line as user background on change and once after a cut, preserving its position between
    /// requests. Switching it off excludes the line altogether.
    pub environment_tail: bool,
    /// Whether the fish school is on for this turn (the harness sets it from the
    /// committed connections document's `fishSchool.enabled`). On, the loop injects one
    /// model-visible reminder after the first mutating tool step when no `task.spawn`
    /// has been called yet: the switch is an authorisation, not a suggestion, and a
    /// silent solo run is exactly what the school is meant to prevent (S5, 2026-12-18).
    pub fish_school_enabled: bool,
    /// Installed only on parent turns that may delegate before delivery.
    pub fish_review: Option<Arc<dyn FishReviewPort>>,
}

impl LoopConfig {
    /// The total wall clock this turn is actually bounded by, or `None` when nobody stated one.
    ///
    /// **Only [`LoopConfig::wall_clock_explicit`] is a statement.** A number in
    /// `budget.max_wall_clock_ms` is not: the build's own default lives there, and so does the
    /// arithmetic a budget top-up performs on that default. An unstated turn must keep working
    /// while it makes progress (its request budget, token gate and any explicitly configured
    /// shape ceilings still bound it), and a top-up must not turn the default into a ceiling
    /// nobody asked for.
    ///
    /// Every production caller that means a limit sets the flag: the launch
    /// (`--max-wall-clock-ms`), a goal's remaining bound, and a child's resolved bound. Tests
    /// and embedders that write a number directly state it by setting the flag too.
    pub fn wall_clock_limit_ms(&self) -> Option<u64> {
        self.wall_clock_explicit
            .then_some(self.budget.max_wall_clock_ms)
    }

    /// The ceiling on model requests in one turn, when the caller explicitly set one.
    ///
    /// `None` is the default: a normal long task may run hundreds of requests and is
    /// bounded by the model's context window, wall clock, progress/repeat/failure
    /// ceilings and any explicit token budget. `--max-requests N` states `Some(N)` and
    /// is honoured as a hard request ceiling; a budget top-up extends that explicit
    /// ceiling when it exists.
    pub fn request_limit(&self) -> Option<u64> {
        self.budget.max_model_requests
    }
}

/// Shared default duration for two independent human-decision clocks, in milliseconds.
/// Each approval and question starts its own expiry window.
///
/// Consumed twice, and each consumer states its own consequence:
///
/// * `LoopConfig::approval_timeout_ms` stamps `expires_at` on the published `ApprovalRequest`
///   (`runner/tool_call.rs`). An approval nobody answers is recorded `expired` and the gated
///   operation fails closed — "nobody said no" is still not a yes.
/// * `LoopConfig::question_timeout_ms` stamps `expires_at` on `question_pending`. A question
///   nobody answers is answered by the default the turn itself declared, because the turn may
///   not be left waiting on a person who is not coming back.
///
/// This is a **user-decision TTL**, not a model request timeout: a slow endpoint and an
/// absent person are different failures. The model path has no fixed per-request deadline by
/// default (see [`MODEL_REQUEST_TIMEOUT_MS`]) and is bounded by the stream-idle watchdog and
/// any explicit turn wall clock. Both fields ([`LoopConfig::approval_timeout_ms`] and
/// [`LoopConfig::question_timeout_ms`]) remain configurable for products that want a
/// different approval/question expiry.
const USER_DECISION_TIMEOUT_MS: u64 = 120_000;

/// The default allowance for expensive automatic verification follow-ups in one turn.
///
/// Three, from the stop-hook rule this is ported from (`STOP_FOLLOW_UP_LIMIT` in
/// `dim-agent-capabilities/src/hooks/runner.rs`): a turn gets three consecutive chances to
/// act on what the check said. Configurable through
/// [`LoopConfig::verification_follow_up_limit`]; it bounds only that follow-up loop, never
/// the ordinary rounds of a goal or coding turn.
pub const DEFAULT_VERIFICATION_FOLLOW_UP_LIMIT: u32 = 3;

/// How long a parent turn waiting to deliver lets its own still-running child stay quiet
/// before it stops waiting, in milliseconds.
///
/// This is an **idle** allowance, not a total cap: every observable progress signal (the
/// running count dropping, the child's coordinate text moving, or its adopted result
/// changing) resets the clock, and an explicit turn wall clock remains the hard ceiling.
/// The build default is 20 s; tests and deployments that want a different wait set
/// [`LoopConfig::child_close_idle_ms`].
pub const DEFAULT_CHILD_CLOSE_IDLE_MS: u64 = 20_000;

/// The default ceiling on **one** model request, in milliseconds.
///
/// `0` means no per-request absolute deadline: a healthy long task is bounded by the
/// explicit turn wall clock (when stated) and by the stream-idle watchdog (300 s per
/// phase, reset by every valid chunk), never by a fixed whole-request duration. A caller
/// that explicitly configures `request_timeout_ms > 0` still gets a per-request cap
/// (`min(this, remaining wall clock)`), and a fired cap is reported as a provider fact.
const MODEL_REQUEST_TIMEOUT_MS: u64 = 0;

impl Default for LoopConfig {
    fn default() -> Self {
        LoopConfig {
            provider_id: "test-scripted".to_string(),
            // Empty on purpose: a model name is configuration, never a default. A
            // real provider refuses an empty id instead of naming some other model.
            model_id: String::new(),
            // Empty on purpose: the top-level agent runs as no configured role.
            role_id: String::new(),
            // Empty on purpose: a runner that was handed no connection names none. The harness's
            // launch and role paths state the connection they resolved (CACHE Task 1 P2-1).
            connection_id: String::new(),
            endpoint: String::new(),
            endpoint_digest: String::new(),
            system_prompt: "You are the pet harness. Use tools when asked, then answer."
                .to_string(),
            max_output_tokens: None,
            budget: BudgetConfig::default(),
            progress: progress::ProgressLimits::default(),
            context_threshold_permille: 0,
            turn_checkpoints: false,
            resource_budget: false,
            request_limit_explicit: false,
            wall_clock_explicit: false,
            provider_refuses_before_dispatch: false,
            mode: PermissionMode::NonInteractive,
            interactive: false,
            ui_available: false,
            source_kind: SourceKind::Cli,
            max_repair_attempts: 1,
            verification_follow_up_limit: DEFAULT_VERIFICATION_FOLLOW_UP_LIMIT,
            child_close_idle_ms: DEFAULT_CHILD_CLOSE_IDLE_MS,
            approval_timeout_ms: USER_DECISION_TIMEOUT_MS,
            question_timeout_ms: USER_DECISION_TIMEOUT_MS,
            request_timeout_ms: MODEL_REQUEST_TIMEOUT_MS,
            stream_idle_enabled: true,
            stream_idle: StreamIdlePolicy::default(),
            retry_backoff: RetryBackoff::default(),
            parallel_read_only: true,
            environment_tail: true,
            fish_school_enabled: false,
            fish_review: None,
        }
    }
}

// ---------------------------------------------------------------------------
// Display port (transport-facing, never persisted as events)
// ---------------------------------------------------------------------------

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DisplayStream {
    AssistantText,
    AssistantReasoning,
    ToolOutput,
}

/// What the request behind a delta was asked for.
///
/// `DisplayStream` says **which half** of a model reply this is, not **whose** words they
/// are: not every request this loop makes is the agent answering the person. A compaction
/// cut's summary is one of the others — the loop asks the model, validates the answer and
/// stores it with the cut, and a transport that showed it on `assistant_text` was showing the
/// summariser's words as the agent's own (measured on a three-prompt ACP session whose
/// history was cut three times: nine requests' worth of assistant text on the wire for six
/// published messages). A transport needs this fact to file that stream under the cut
/// instead; it is decided here, by the intent the caller already states, and never inferred
/// from what the text looks like.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum DisplayPurpose {
    /// A round or a finalization: the model is answering, so the text is the agent's.
    Answer,
    /// A compaction's summary request: the text is the summary the loop will validate and
    /// store with the cut. It is not a message the person was sent, and `stream` says
    /// nothing about that — this does.
    CompactionSummary,
}

#[derive(Clone, Copy, Debug)]
pub struct DisplayUpdate<'a> {
    pub identity: &'a Identity,
    pub stream: DisplayStream,
    /// What this request was made for. A transport that has a channel of its own for a
    /// cut's summary reads this; one that has none still must not call the text an answer.
    pub purpose: DisplayPurpose,
    /// This stream's own counter; never compared with a durable sequence.
    pub revision: u64,
    /// The first chunk of a new request replaces any earlier draft on this stream.
    pub replace: bool,
    pub delta: &'a str,
    /// Full text so far, so a transport that dropped frames can supersede them
    /// with one snapshot instead of leaving a hole.
    pub full_text: &'a str,
    pub complete: bool,
}

#[cfg(feature = "test-terminal-boundary")]
#[doc(hidden)]
pub mod test_terminal_boundary {
    use std::{collections::HashMap, sync::Mutex};

    type Probe = Box<dyn FnOnce() + Send>;
    static PROBES: std::sync::LazyLock<Mutex<HashMap<String, Probe>>> =
        std::sync::LazyLock::new(Default::default);

    pub fn install(session: String, probe: Probe) {
        assert!(PROBES.lock().unwrap().insert(session, probe).is_none());
    }

    pub(crate) fn reach(session: &str) {
        let probe = PROBES.lock().unwrap().remove(session);
        if let Some(probe) = probe {
            probe();
        }
    }
}

pub trait DisplaySink: Send + Sync {
    fn display(&self, update: DisplayUpdate<'_>);
    fn diagnostic(&self, identity: &Identity, kind: &str, note: &str);
    fn durable(&self, event: &EventEnvelope);
    /// The provider, turn owner or a turn-end hook still owes a stop proof of its own.
    fn owner_stop_unconfirmed(&self, _identity: &Identity) {}
}

#[derive(Clone, Debug, Default)]
pub struct NullDisplay;

impl DisplaySink for NullDisplay {
    fn display(&self, _update: DisplayUpdate<'_>) {}
    fn diagnostic(&self, _identity: &Identity, _kind: &str, _note: &str) {}
    fn durable(&self, _event: &EventEnvelope) {}
}

// ---------------------------------------------------------------------------
// Turn request and report
// ---------------------------------------------------------------------------

#[derive(Clone, Debug)]
pub struct TurnRequest {
    pub identity: Identity,
    pub submission_id: String,
    pub receipt: AcceptanceReceipt,
    pub payload_digest: String,
    pub intent_kind: IntentKind,
    /// Who submitted this turn, when the submitter can say so.
    ///
    /// The `user_intent` event has always carried a `sourceKind`, but it was read off the
    /// process-wide [`LoopConfig`], so every turn a process ran was recorded under one
    /// transport — a turn the UI submitted was logged as `cli` as soon as the process had
    /// been configured that way. The transport is a fact about *this* submission, not
    /// about the process, so it travels with the request.
    ///
    /// `None` is the honest answer for a submitter that cannot name its own transport
    /// (the submission payload has no such field — see `contracts/submit-acceptance.md`),
    /// and it falls back to the configured default rather than inventing a value.
    pub source_kind: Option<SourceKind>,
    pub content: String,
    /// The rules the hosting application derived for this turn, kept in the layer they
    /// were written for.
    ///
    /// H0-A02: the host used to flatten its system section, its history and this turn's
    /// request into **one** string and submit that as the turn's text, so on the wire the
    /// model received a single `user` message that contained its own standing rules. The
    /// sources were then unrecoverable — a rule the operator set, a past assistant turn
    /// and the user's own words all had equal standing, and nothing said which was which.
    ///
    /// This field is that system section, carried as data. [`TurnRequest::content`] is
    /// then only the user's request. The loop composes the two into different messages,
    /// so the wire shows the same division the host intended.
    ///
    /// It is populated **only** by the trusted submission path in `pet-harness`, from the
    /// versioned `payload.context` object. Nothing the model produces can reach it, and a
    /// role marker typed into the request text stays inside the user message: there is no
    /// code path that promotes text to a system layer.
    pub host_system: Option<String>,
    pub verification: Option<VerifySpec>,
    /// Files the model itself is meant to receive (D4.5-A9).
    ///
    /// Empty for every text-only turn, which is every turn this harness ran before the
    /// field existed; the payload digest covers these declarations, so the submission
    /// identity binds the exact attachment list that was accepted.
    pub attachments: Vec<TurnAttachment>,
}

/// Synchronous terminal arbitration for a single externally owned attempt.
pub type TerminalCommit =
    dyn Fn(&Identity, TerminalState, &[pet_store::NewEvent]) -> SealDecision + Send + Sync;

pub enum SealDecision {
    Sealed,
    MustCancel,
    NotOwner,
}

#[derive(Clone)]
pub struct TurnControl {
    pub cancel: CancelToken,
    pub display: Arc<dyn DisplaySink>,
    pub approvals: Arc<dyn ApprovalBroker>,
    pub steering: Arc<dyn SteeringQueue>,
}

impl TurnControl {
    pub fn headless(cancel: CancelToken) -> TurnControl {
        TurnControl {
            cancel,
            display: Arc::new(NullDisplay),
            approvals: Arc::new(RefusingBroker),
            steering: Arc::new(SharedSteering::new()),
        }
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TurnReport {
    pub turn_id: String,
    pub terminal_state: TerminalState,
    pub reason_codes: Vec<ReasonCode>,
    pub terminal_event_id: String,
    pub terminal_sequence: u64,
    pub terminal_event: EventEnvelope,
    pub verification_id: Option<String>,
    pub verification_verdict: Option<Verdict>,
    pub answer: String,
    pub model_calls: u64,
    pub tool_executions: u64,
    /// Diagnostic only. Nothing in this loop stops because a round counter was hit.
    pub rounds: u64,
    pub finalization_attempts: u64,
    /// Tokens the provider reported, summed over the turn's requests.
    ///
    /// Only measurements are here. A request without a provider report adds nothing —
    /// it is visible as [`TurnReport::usage_missing_requests`] instead of as a zero.
    pub tokens_measured: u64,
    /// Tokens charged for requests the provider **served** without reporting usage,
    /// from [`USAGE_ESTIMATOR_VERSION`]. This is what keeps the token budget from being
    /// bypassed, and it is deliberately *not* part of `tokens_measured`.
    ///
    /// W8-BUDGET ① narrowed this number: a request the endpoint answered with no body
    /// at all is not estimated here any more. Nothing was served, so there is nothing to
    /// estimate; its conservative charge is in [`TurnReport::tokens_reserved`].
    pub tokens_estimated: u64,
    /// Tokens **reserved** against the token budget for requests the endpoint answered
    /// with no body at all (W8-BUDGET ①): an error status, a refused connection, or a
    /// cancellation before the first byte.
    ///
    /// These requests are named in [`TurnReport::usage_reserved_requests`]. The number is
    /// charged like an estimate — a request nobody answered must not make a turn free —
    /// but it is *not* an estimate of anything served, and it never enters
    /// `tokens_estimated`.
    #[serde(default)]
    pub tokens_reserved: u64,
    /// True iff every request in this turn had a provider-reported usage.
    pub usage_complete: bool,
    /// Logical request ids whose latest attempt still has no provider report.
    pub usage_missing_requests: Vec<String>,
    /// Logical request ids the endpoint answered with no body, whose charge is a
    /// reservation rather than an estimate (W8-BUDGET ①).
    #[serde(default)]
    pub usage_reserved_requests: Vec<String>,
    /// One row per request: what it measured, under which cache epoch, and how the
    /// prefix compared with the request before it.
    pub request_usage: Vec<RequestUsageRecord>,
    /// The blobs of the bounded finalization attempts this turn wrote, so the records
    /// are reachable instead of being written and forgotten.
    #[serde(default)]
    pub finalization_records: Vec<pet_kernel::BlobRef>,
    /// The `cancel_resolution` object a cancelled turn published (D4.5-A6): the
    /// 19-field cancel payload, the per-tool resolutions and the deterministic facts.
    ///
    /// This is the *same JSON* the durable `cancel_resolution` event carries — echoed
    /// here for the one-shot `run` summary, not a second record. The durable copy and
    /// the client's copy are the event and nothing else.
    #[serde(default)]
    pub cancel_resolution: Option<Value>,
    /// The event id of that durable record, so a caller can point at it directly.
    #[serde(default)]
    pub cancel_resolution_event_id: Option<String>,
    pub events_written: u64,
    #[serde(default)]
    pub active_ms: u64,
    pub execution_quiescent: bool,
    pub side_effect_unknown: bool,
    pub exit_code: i32,
    /// Every image the submission declared and what happened to it (D4.5-A9).
    ///
    /// Empty on a text-only turn, skipped in serialization so a summary of such a turn is
    /// byte-for-byte what it was.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub images: Vec<ImageReport>,
}

impl TurnReport {
    pub fn exit_code_for(state: TerminalState) -> i32 {
        match state {
            TerminalState::Completed => 0,
            TerminalState::Failed => 1,
            TerminalState::BudgetExhausted => 3,
            TerminalState::Cancelled => 4,
            // Delivered, never independently verified: its own code, because a script that
            // reads every non-zero exit as "it failed" would be wrong about this one
            // (W30-N07 §2). Produced by `TurnSession::finish_delivered_unverified` on a
            // submission that declared no criterion.
            TerminalState::DeliveredUnverified => 5,
        }
    }

    /// The turn's usage rollup, projected onto `$defs.usageRollup` of the context
    /// contract. A cache of the rows beside it, never an authority.
    pub fn usage_rollup(&self, identity: &Identity) -> Value {
        usage_rollup(
            &self.request_usage,
            identity,
            &self.turn_id,
            self.usage_complete,
            &self.usage_missing_requests,
        )
    }
}

#[derive(Debug)]
pub enum LoopError {
    Store(StoreError),
    Internal(String),
    /// The prompt cannot fit the model's declared window, so no request was sent.
    ///
    /// This is a fact about the *window*, not a defect in the harness, and it has its own
    /// terminal code (`context_overflow_unrecoverable`). It used to be an `Internal`,
    /// which reached the record as `internal_error` and told every reader — the user, the
    /// UI, the next reviewer — that the loop had broken.
    ContextOverflow(String),
    /// The bounded overflow recovery refused to re-send: the next prompt is still at or
    /// above the prompt that was actually refused, so nothing was sent.
    ///
    /// A separate variant from [`LoopError::ContextOverflow`] because the caller already
    /// ran the declared shrinks: the round settles with its own terminal report (the
    /// existing pre-send refusal contract), while a prompt that cannot fit the window at
    /// all still travels out as `ContextOverflow`.
    ContextOverflowRecovery(String),
}

impl std::fmt::Display for LoopError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            LoopError::Store(error) => write!(formatter, "store: {error}"),
            LoopError::Internal(message) => write!(formatter, "loop: {message}"),
            LoopError::ContextOverflow(message) => {
                write!(formatter, "loop: context overflow: {message}")
            }
            LoopError::ContextOverflowRecovery(message) => {
                write!(formatter, "loop: context overflow: {message}")
            }
        }
    }
}

impl std::error::Error for LoopError {}

impl LoopError {
    /// The terminal reason code for a turn that failed inside the loop.
    ///
    /// Two codes, and which one is used is the whole point: a **named** fact about the
    /// model's window is `context_overflow_unrecoverable`, everything else is
    /// `internal_error`. Both are registered codes, and the detail is what makes the
    /// record useful — a `failed` terminal without one is rejected at write time, so the
    /// text is never allowed to be empty.
    fn as_reason_code(&self) -> ReasonCode {
        let detail = self.to_string();
        let detail = if detail.trim().is_empty() {
            "the turn failed without a message".to_string()
        } else {
            detail
        };
        let code = match self {
            // A window that cannot hold its own prompt is a named, registered fact
            // (`REASON_CODES_FAILED`), not a harness defect.
            LoopError::ContextOverflow(_) | LoopError::ContextOverflowRecovery(_) => {
                "context_overflow_unrecoverable"
            }
            // A write that lost the lock past every attempt is an environment fact with
            // its own next action ("the store is held, come back"), not a defect in this
            // process. Reporting it as `internal_error` made a lock indistinguishable from
            // a bug — the same conflation that let a locked store look like a hang.
            LoopError::Store(StoreError::Busy(_)) => "storage_busy",
            _ => "internal_error",
        };
        ReasonCode::new(code, Some(&detail))
    }
}

impl From<StoreError> for LoopError {
    fn from(error: StoreError) -> LoopError {
        LoopError::Store(error)
    }
}

/// The one spelling of one committed operation's fact.
///
/// Four records state this string — the cancel resolution's `partialFacts`, the budget
/// terminal's and the failed terminal's `partialResultsRef`, and (since W70) the
/// recovery settlement's — and one of them reads it back out of durable rows alone
/// (`pet_loop::recovery`). One spelling, so a reader comparing two of them is comparing
/// the same thing.
pub(crate) fn succeeded_fact(operation_id: &str, result_digest: &str) -> String {
    // `operation_id` in the ledger and durable `tool_result` rows already carries
    // `operation:`. Encode the prefix exactly once so `operation:operation:` never leaks.
    let bare = operation_id
        .strip_prefix("operation:")
        .unwrap_or(operation_id);
    format!("operation:{bare}:succeeded:{result_digest}")
}

/// The canonical order of a fact list: byte order, exact duplicates removed, different
/// operations never merged — two operations that produced the same bytes are two facts
/// because they are two operations.
pub(crate) fn canonical_facts<I: IntoIterator<Item = String>>(facts: I) -> Vec<String> {
    let mut facts: Vec<String> = facts.into_iter().collect();
    facts.sort_by(|left, right| left.as_bytes().cmp(right.as_bytes()));
    facts.dedup();
    facts
}

/// `partialResultsRef` and the digest the record states, for a fact list.
///
/// One implementation for every settlement that hands over committed work — the cancel
/// resolution, the budget terminal, the failed terminal and the recovery settlement —
/// because a reader compares them: the same facts must produce the same canonical array
/// and the same digest, whichever one ended the turn. `None` when the list is empty,
/// which is the only reading the contract leaves for "no progress".
///
/// The put's claim comes back with the bytes: every caller writes the record that names the
/// digest in its own settlement batch, so the release has to wait for that batch.
pub(crate) fn partial_results_record_owned(
    store: &Store,
    turn_id: &str,
    facts: &[String],
) -> Result<(Option<pet_store::BlobPut>, String), LoopError> {
    let digest = payload_digest(&json!({
        "turnId": turn_id,
        "partialFacts": facts,
    }))
    .map_err(|error| LoopError::Internal(error.to_string()))?;
    if facts.is_empty() {
        return Ok((None, digest));
    }
    // The blob holds the canonical compact array, so a reader can compare the bytes
    // with the facts the record states; the digest above is over
    // `{turnId, partialFacts}` and deliberately not over these bytes.
    let bytes =
        canonicalize(&json!(facts)).map_err(|error| LoopError::Internal(error.to_string()))?;
    Ok((Some(store.put_blob_owned(bytes.as_bytes())?), digest))
}

/// Cuts `text` to at most `limit` characters, keeping both its opening and final
/// constraints and marking the omission.
///
/// Characters, not bytes: a finding about a Chinese path must not be cut inside a
/// character, and both callers state their limit in characters (the feedback limit and
/// the contract's `reasonCodes[].detail` ceiling).
fn bounded(text: &str, limit: usize) -> String {
    if text.chars().count() <= limit {
        return text.to_string();
    }
    let notice = format!("\n[truncated at the {limit}-character limit]");
    let keep = limit.saturating_sub(notice.chars().count());
    if keep == 0 {
        return notice.chars().take(limit).collect();
    }
    let head = keep / 2;
    let tail = keep - head;
    let total = text.chars().count();
    let mut cut: String = text.chars().take(head).collect();
    cut.push_str(&notice);
    cut.extend(text.chars().skip(total - tail));
    cut
}

/// What one failing verification evidence entry is about, in one line.
///
/// Only the three reference shapes the verifier contract defines: a path, an
/// attestation, or the command that ran. A shape it does not know is named by its
/// `refType` rather than dumped, so a future evidence kind cannot smuggle an arbitrary
/// payload into the model's input.
fn evidence_reference(evidence: &Value) -> String {
    let reference = &evidence["reference"];
    if let Some(path) = reference["path"].as_str() {
        return path.to_string();
    }
    if let Some(attestation) = reference["attestation"].as_str() {
        return attestation.to_string();
    }
    if let Some(argv) = reference["command"]["argv"].as_array() {
        return argv
            .iter()
            .filter_map(|part| part.as_str())
            .collect::<Vec<_>>()
            .join(" ");
    }
    reference["refType"]
        .as_str()
        .unwrap_or("unstated reference")
        .to_string()
}

/// One failing check, as the model is told about it: what failed, where, and — for a
/// command — what the command itself said.
///
/// The command's own words are the whole point. A finding that reads `exit 1` sends the
/// model looking for a cause it cannot see; a finding that quotes
/// `E: sections 1-4 missing; b2 FAIL` names the work to do. The quote comes from the
/// verification result (the verifier recorded it, bounded and redacted) — never from a
/// second run of the command, never from another tool's output.
fn failing_evidence_bullet(evidence: &Value) -> String {
    let kind = evidence["kind"].as_str().unwrap_or("evidence");
    let confirms = evidence["confirms"].as_str().unwrap_or_default();
    let mut text = format!(
        "- {} ({}): {}",
        kind,
        if confirms.is_empty() { "?" } else { confirms },
        evidence_reference(evidence)
    );
    if let Some(exit_code) = evidence["exitCode"].as_i64() {
        text.push_str(&format!(", exit {exit_code}"));
    }
    let summary = evidence["summary"].as_str().unwrap_or_default();
    if kind == "command_output" {
        if let Some(stream) = verify::selected_stream(summary) {
            text.push_str(&format!(
                "\n  captured {} ({}):",
                stream.name,
                stream.describe()
            ));
            let quoted = failure_focused_quote(&stream.body, CAPTURE_QUOTE_LIMIT);
            for line in quoted.lines() {
                text.push_str("\n  ");
                text.push_str(line);
            }
            if quoted.chars().count() < stream.body.chars().count() {
                text.push_str("\n  [the rest was cut here; the bounded capture is in the result]");
            }
            return text;
        }
    }
    if !summary.is_empty() {
        text.push_str(&format!(" — {summary}"));
    }
    // For a file the verifier digested itself, both digests are the finding: what it
    // read and what was expected.
    if matches!(kind, "file_digest" | "file_state") {
        if let Some(digest) = evidence["digest"].as_str() {
            text.push_str(&format!("\n  actual {digest}"));
        }
    }
    text
}

/// What a gap in a quote says: lines were dropped here, and the whole capture is still
/// in the verification result.
const GAP_MARKER: &str = "[... lines left out ...]";

/// The quote, and whether it was chosen by what the lines say rather than by where they
/// sit. The capture in the verifier uses the same chooser, so a failing line the quote
/// would have kept is never dropped before the quote is built.
pub(crate) struct Quote {
    pub text: String,
    /// True when the body did not fit and failing lines were given the budget first.
    pub failure_focused: bool,
}

fn failure_focused_quote(body: &str, limit: usize) -> String {
    failure_focused_window(body, limit).text
}

/// The part of a captured stream that a finding quotes.
///
/// A check that reports per artifact — three documents, each with its own block of PASS
/// lines — can spend a plain head of the text on passes: the failing documents then sit
/// at character 1 190 of a 1 200-character capture, and a plain head of
/// [`CAPTURE_QUOTE_LIMIT`] never reaches them. The model is told every file is fine and
/// nothing about the two that are not.
///
/// So the quote is chosen by what the lines *say* rather than by where they sit: every
/// line carrying a [`FAILURE_MARKERS`] marker is kept, then the line on each side of it
/// (a verdict and its cause are adjacent lines far more often than not), then the ending
/// — the last lines of the stream, where a traceback, a compiler and a test runner state
/// the cause last — and only then the rest, the PASS lines, with whatever budget those
/// leave. Lines are emitted in their original order, and a place where lines were left
/// out says so, so a check that fails quietly reads differently from one whose log was
/// trimmed.
///
/// The ending is reserved because the line that names the cause frequently carries no
/// marker of its own: a Python traceback ends in `SystemExit: 2`, a test summary in
/// `========================= 1 failed in 0.05s =========================`, and the
/// exception signature — `ModuleNotFoundError: No module named 'x'` — sits on the last
/// line of a screen of `runpy` frames. Without it, a trimmed capture of that traceback
/// was start-up frames from top to bottom and the answer was cut off.
///
/// Two shapes must not become empty or misleading: a capture with no marker at all is
/// quoted from its head, exactly as before, and a capture whose lines all fit is quoted
/// whole.
///
/// The verifier's own capture (see `verify::CAPTURE_CHARS`) goes through the same
/// chooser before it bounds the text, so a failing line is never dropped before this
/// function is given the chance to keep it; the only difference is the budget.
fn failure_focused_window(body: &str, limit: usize) -> Quote {
    /// The line that says something did not pass.
    const VERDICT: u8 = 0;
    /// A line of the ending, where the cause of a failure is stated last.
    const CLOSING: u8 = 1;
    /// A line next to a verdict, which is where the cause usually sits.
    const CONTEXT: u8 = 2;
    /// A line with nothing failing in it.
    const FILL: u8 = 3;
    /// How much of the budget the ending may keep for itself.
    const CLOSING_SHARE: usize = 3;

    let lines: Vec<&str> = body.lines().collect();
    let failing: Vec<usize> = lines
        .iter()
        .enumerate()
        .filter(|(_, line)| carries_failure_marker(line))
        .map(|(index, _)| index)
        .collect();
    let cut = body.chars().count() > limit;
    if failing.is_empty() {
        return Quote {
            text: body.chars().take(limit).collect(),
            failure_focused: false,
        };
    }

    let mut rank = vec![FILL; lines.len()];
    for &index in &failing {
        rank[index] = VERDICT;
        let first = index.saturating_sub(1);
        let last = (index + 1).min(lines.len() - 1);
        for slot in &mut rank[first..=last] {
            if *slot == FILL {
                *slot = CONTEXT;
            }
        }
    }

    // The ending, reserved before the passing fill: read from the last line upward, so a
    // long head cannot spend the whole budget before the line that names the cause is
    // reached. The last line is always eligible, because a line longer than its share is
    // still the answer; the rest of the share is what bounds it.
    let closing = (limit / CLOSING_SHARE).max(1);
    let mut closing_used = 0;
    for index in (0..lines.len()).rev() {
        let cost = lines[index].chars().count() + 1;
        if closing_used > 0 && closing_used + cost > closing {
            break;
        }
        closing_used += cost;
        if rank[index] != VERDICT {
            rank[index] = CLOSING;
        }
    }

    // Kept by rank, so a long passing block ahead of the failing files cannot spend the
    // budget before the failing lines are reached.
    let cost = |index: usize| lines[index].chars().count() + 1;
    let mut kept = vec![false; lines.len()];
    let mut used = 0;
    for tier in [VERDICT, CLOSING, CONTEXT, FILL] {
        for (index, _) in lines.iter().enumerate() {
            if kept[index] || rank[index] != tier {
                continue;
            }
            if used + cost(index) > limit {
                continue;
            }
            kept[index] = true;
            used += cost(index);
        }
    }
    if !kept.contains(&true) {
        // Not even one line fits whole: show as much of the first failing line as there
        // is room for, because a marker where the finding should be tells the model
        // nothing.
        return Quote {
            text: lines[failing[0]].chars().take(limit).collect(),
            failure_focused: cut,
        };
    }

    // The gap markers are small but they are not free, and how many there are is known
    // only once the lines are chosen — so they are paid for by giving back whole lines:
    // the passing ones first, their context next, and the ending last, never a verdict.
    let mut quote = assemble_quote(&lines, &kept);
    for tier in [FILL, CONTEXT, CLOSING] {
        while quote.chars().count() > limit {
            let Some(index) = (0..lines.len())
                .rev()
                .find(|index| kept[*index] && rank[*index] == tier)
            else {
                break;
            };
            kept[index] = false;
            quote = assemble_quote(&lines, &kept);
        }
    }
    let text = if quote.chars().count() > limit {
        quote.chars().take(limit).collect()
    } else {
        quote
    };
    Quote {
        text,
        failure_focused: cut,
    }
}

/// The kept lines in their original order, with a marker wherever lines were left out.
fn assemble_quote(lines: &[&str], kept: &[bool]) -> String {
    let mut quote = String::new();
    let mut left_out = 0;
    for (index, line) in lines.iter().enumerate() {
        if !kept[index] {
            left_out += 1;
            continue;
        }
        if left_out > 0 {
            quote.push_str(GAP_MARKER);
            quote.push('\n');
            left_out = 0;
        }
        quote.push_str(line);
        quote.push('\n');
    }
    if left_out > 0 {
        quote.push_str(GAP_MARKER);
        quote.push('\n');
    }
    quote.trim_end_matches('\n').to_string()
}

/// Whether a line of captured output says that something did not pass.
fn carries_failure_marker(line: &str) -> bool {
    let lowered = line.to_lowercase();
    FAILURE_MARKERS
        .iter()
        .any(|marker| lowered.contains(marker))
}

#[cfg(test)]
mod tool_table_identity_tests {
    use crate::runner::{context_identity_with_tools, tool_schema_digest};
    use pet_kernel::ports::ToolDeclaration;

    fn declaration(name: &str) -> ToolDeclaration {
        ToolDeclaration {
            name: name.to_string(),
            description: "a tool".to_string(),
            parameters: serde_json::json!({"type": "object"}),
        }
    }

    /// The digest of "no tools" is the digest of an empty declarations array — not a blank string
    /// and not the digest of the table the turn happens to hold. A finalization carries no tools,
    /// so this is the identity it must be booked under.
    #[test]
    fn an_empty_tool_table_has_its_own_digest() {
        let empty = tool_schema_digest(&[]);
        let declared = tool_schema_digest(&[declaration("fs.read")]);
        assert_ne!(empty, declared);
        assert_eq!(
            empty,
            pet_kernel::canonical::payload_digest(&serde_json::json!([])).expect("digest")
        );
    }

    /// The whole chain, with the real functions: the identity a finalization is made as carries
    /// the empty table's digest, the resulting epoch differs from the round's, and the request's
    /// messages are unchanged.
    #[test]
    fn a_request_with_no_tools_is_a_different_domain_than_the_same_words_with_them() {
        let budget = pet_context::ContextBudget::for_model(
            pet_kernel::ports::ModelLimits::declared(32_768, 4_096).expect("32k window"),
            None,
        );
        let state = pet_context::build("system", &[], None, &budget);
        let base = pet_context::ContextIdentity {
            profile_id: "profile:p".to_string(),
            provider_id: "provider:openai_chat".to_string(),
            model_id: "model:m".to_string(),
            role_id: String::new(),
            session_id: "session:s".to_string(),
            branch_id: "branch:b".to_string(),
            tool_schema_digest: String::new(),
            tool_names: Vec::new(),
            connection_id: String::new(),
            endpoint: String::new(),
            endpoint_digest: String::new(),
            workspace_root: String::new(),
        };
        let with_tools = context_identity_with_tools(&base, &[declaration("fs.read")]);
        let without_tools = context_identity_with_tools(&base, &[]);
        let round = state.made_with(&with_tools).expect("restated");
        let finalization = state.made_with(&without_tools).expect("restated");
        assert_ne!(
            round.cache_epoch, finalization.cache_epoch,
            "a finalization is booked under the empty table, so its epoch cannot be the round's"
        );
        assert_eq!(
            finalization
                .request_projection
                .as_ref()
                .expect("projection")
                .epoch_identity
                .tool_schema
                .digest,
            tool_schema_digest(&[])
        );
        assert_eq!(finalization.stable_prefix, round.stable_prefix);
        assert_eq!(finalization.messages(), round.messages());
    }
}

#[cfg(test)]
mod read_media_tests {
    use crate::attachments::media_part;
    use pet_kernel::ports::{ToolMediaFact, VISION_BASIS_NATIVE};

    fn fact(basis: &str, wire: Option<&str>) -> ToolMediaFact {
        ToolMediaFact {
            kind: "image".to_string(),
            source: "chart.png".to_string(),
            mime: "image/png".to_string(),
            sha256: "sha256:file".to_string(),
            bytes: 67,
            wire_sha256: wire.map(str::to_string),
            wire_bytes: wire.map(|_| 67),
            data_base64: Some("AAAA".to_string()),
            reason: None,
            wire_width: None,
            wire_height: None,
            reencode: None,
            vision_basis: basis.to_string(),
        }
    }

    /// B12/F14: only a fact that says "a real image part carries these bytes" may become
    /// one. A text-only fallback — OCR, a description, or anything this harness has not
    /// built yet — is `none`, and `none` never reaches the wire as if it were vision.
    #[test]
    fn only_a_native_image_becomes_an_image_part() {
        let native = media_part(&fact(VISION_BASIS_NATIVE, Some("sha256:wire")))
            .expect("a native image travels");
        assert_eq!(
            native.sha256, "sha256:wire",
            "the part carries the wire digest"
        );
        assert_eq!(native.source, "chart.png");

        for basis in [
            pet_kernel::ports::VISION_BASIS_NONE,
            "ocr_text",
            "described",
        ] {
            assert!(
                media_part(&fact(basis, Some("sha256:wire"))).is_none(),
                "a {basis:?} answer must not travel as a real image part"
            );
        }
        // A native fact with no wire digest is not a part either: the bytes nobody measured
        // are not bytes anyone may claim were sent.
        assert!(media_part(&fact(VISION_BASIS_NATIVE, None)).is_none());
    }
}

#[cfg(test)]
mod attachment_budget_tests {
    use super::*;
    use crate::attachments::{load_image, LoadedImage};
    use pet_kernel::canonical::sha256_digest;

    fn png(width: u32, height: u32, body: usize) -> Vec<u8> {
        let mut bytes = vec![0x89, b'P', b'N', b'G', 0x0D, 0x0A, 0x1A, 0x0A];
        bytes.extend_from_slice(&[0, 0, 0, 13]);
        bytes.extend_from_slice(b"IHDR");
        bytes.extend_from_slice(&width.to_be_bytes());
        bytes.extend_from_slice(&height.to_be_bytes());
        bytes.extend_from_slice(&[8, 6, 0, 0, 0]);
        bytes.resize(body.max(bytes.len()), 0u8);
        bytes
    }

    fn submit(root: &std::path::Path, name: &str, bytes: &[u8]) -> LoadedImage {
        let path = root.join(name);
        std::fs::write(&path, bytes).expect("fixture");
        let digest = sha256_digest(bytes);
        load_image(
            root,
            &TurnAttachment {
                kind: AttachmentKind::Image,
                path: name.to_string(),
                bytes: bytes.len() as u64,
                sha256: Some(digest),
            },
        )
    }

    /// The same pixel budget `fs.read` enforces, on the submission path: a screenshot a user
    /// drags in and a screenshot a tool reads reach the same endpoint, so a ceiling that only
    /// one of them enforced would make the other a way around it.
    #[test]
    fn a_submitted_screenshot_past_the_edge_budget_is_refused_with_the_target_size() {
        let root = std::env::temp_dir().join(format!(
            "pet-loop-attach-big-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        std::fs::create_dir_all(&root).expect("root");
        let image = submit(&root, "shot.png", &png(8000, 8000, 4096));
        let LoadedImage::Refused { reason, .. } = image else {
            panic!("an 8000x8000 submission must be refused: {image:?}")
        };
        assert!(
            reason.contains("2048"),
            "the refusal must name the edge ceiling: {reason}"
        );
        assert!(
            reason.contains("8000"),
            "the refusal must say what the picture is: {reason}"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn a_submitted_screenshot_inside_the_budget_still_travels() {
        let root = std::env::temp_dir().join(format!(
            "pet-loop-attach-ok-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        std::fs::create_dir_all(&root).expect("root");
        let image = submit(&root, "shot.png", &png(1920, 1080, 1024));
        assert!(
            image.is_ready(),
            "a 1920x1080 submission is what this path exists for: {image:?}"
        );
        let _ = std::fs::remove_dir_all(&root);
    }

    // -----------------------------------------------------------------------
    // W21 / IMG-SCALE: the submission path scales, from the same function
    // -----------------------------------------------------------------------

    /// A real `width`×`height` PNG — bytes a decoder decodes.
    fn real_png(width: u32, height: u32) -> Vec<u8> {
        let mut image = image::RgbImage::new(width, height);
        for (x, y, pixel) in image.enumerate_pixels_mut() {
            let band = ((y / 61) ^ (x / 512)) as u8;
            *pixel = image::Rgb([
                band.wrapping_mul(37),
                ((y % 251) as u8).wrapping_add(band),
                (x % 256) as u8 ^ band,
            ]);
        }
        use image::codecs::png::{CompressionType, FilterType, PngEncoder};
        use image::ImageEncoder;
        let dynamic = image::DynamicImage::ImageRgb8(image);
        let mut encoded = Vec::new();
        PngEncoder::new_with_quality(&mut encoded, CompressionType::Default, FilterType::Sub)
            .write_image(
                dynamic.as_bytes(),
                dynamic.width(),
                dynamic.height(),
                dynamic.color().into(),
            )
            .expect("encode fixture");
        encoded
    }

    /// Base64 back to bytes. Not `pet_kernel::base64`: a decoder sharing code with the
    /// encoder proves the encoder agrees with itself.
    fn from_base64(text: &str) -> Vec<u8> {
        let mut out = Vec::with_capacity(text.len() / 4 * 3);
        let mut accumulator = 0u32;
        let mut bits = 0u32;
        for byte in text.bytes() {
            let value = match byte {
                b'A'..=b'Z' => byte - b'A',
                b'a'..=b'z' => byte - b'a' + 26,
                b'0'..=b'9' => byte - b'0' + 52,
                b'+' => 62,
                b'/' => 63,
                _ => continue,
            };
            accumulator = (accumulator << 6) | u32::from(value);
            bits += 6;
            if bits >= 8 {
                bits -= 8;
                out.push((accumulator >> bits) as u8);
                accumulator &= (1 << bits) - 1;
            }
        }
        out
    }

    /// The submission path's half of the same rule: a screenshot a user drags in is scaled by
    /// the same function `fs.read` uses, and the copy's size is what reaches the endpoint.
    /// The refusal arm stays for what cannot be scaled at all — which is what the two tests
    /// above still prove — but a 3000-pixel PNG is not that.
    #[test]
    fn a_submitted_screenshot_past_the_edge_budget_is_scaled_not_refused() {
        let root = std::env::temp_dir().join(format!(
            "pet-loop-attach-scale-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        std::fs::create_dir_all(&root).expect("root");
        let png = real_png(3000, 1200);
        let image = submit(&root, "shot.png", &png);
        let LoadedImage::Ready { part, reencode } = image else {
            panic!("a 3000×1200 PNG a decoder accepts must be scaled, not refused: {image:?}")
        };
        // What travels really is within the budget, measured from the bytes rather than read
        // off the record.
        let sent = from_base64(&part.data_base64);
        let (width, height) =
            pet_kernel::media::image_dimensions(&sent).expect("the wire copy is still an image");
        assert!(
            width <= pet_kernel::media::MAX_IMAGE_EDGE
                && height <= pet_kernel::media::MAX_IMAGE_EDGE,
            "the copy is {width}×{height}"
        );
        assert_eq!(part.bytes, sent.len() as u64, "the part counts the copy");
        // Two digests, and they differ: the file is not what travels.
        assert_eq!(part.sha256, sha256_digest(&sent));
        assert_ne!(part.sha256, sha256_digest(&png));
        let record = reencode.expect("a scaled submission is recorded as a re-encode");
        assert_eq!(record.source_mime, "image/png");
        assert_eq!(record.source_width, 3000);
        assert_eq!(record.source_height, 1200);
        assert_eq!(record.source_sha256, sha256_digest(&png));
        assert_eq!(record.source_bytes, png.len() as u64);
        assert_eq!(record.sent_width, width);
        assert_eq!(record.sent_height, height);
        let _ = std::fs::remove_dir_all(&root);
    }

    /// The preservation half: a picture inside every budget is not touched, and its record
    /// says nothing about a re-encode — the field's absence is the statement.
    #[test]
    fn a_submitted_picture_inside_every_budget_is_not_re_encoded() {
        let root = std::env::temp_dir().join(format!(
            "pet-loop-attach-keep-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        std::fs::create_dir_all(&root).expect("root");
        let png = real_png(640, 480);
        let image = submit(&root, "plate.png", &png);
        let LoadedImage::Ready { part, reencode } = image else {
            panic!("a 640×480 PNG travels: {image:?}")
        };
        assert!(reencode.is_none(), "nothing was re-encoded");
        assert_eq!(from_base64(&part.data_base64), png, "the file's own bytes");
        assert_eq!(part.sha256, sha256_digest(&png));
        let _ = std::fs::remove_dir_all(&root);
    }

    /// The record the user and the operator read: a re-encode is visible in the turn's own
    /// facts, and a picture that was not re-encoded produces exactly the record it produced
    /// before this field existed.
    #[test]
    fn the_turn_record_states_a_re_encode_and_stays_silent_otherwise() {
        let unchanged = ImageReport {
            source: "plate.png".to_string(),
            mime: "image/png".to_string(),
            bytes: 67,
            sha256: "sha256:file".to_string(),
            sent: true,
            reason: String::new(),
            reencode: None,
        };
        let json = serde_json::to_value(&unchanged).expect("serialize");
        assert!(
            json.get("reencode").is_none(),
            "a picture that fits adds no field: {json}"
        );
        let scaled = ImageReport {
            reencode: Some(pet_kernel::ports::ImageReencode {
                source_mime: "image/png".to_string(),
                source_bytes: 400_000,
                source_sha256: "sha256:file".to_string(),
                source_width: 3000,
                source_height: 1200,
                sent_width: 2048,
                sent_height: 819,
                jpeg_quality: Some(pet_kernel::media::JPEG_QUALITY),
                alpha_flattened: false,
            }),
            ..unchanged
        };
        let json = serde_json::to_value(&scaled).expect("serialize");
        assert_eq!(json["reencode"]["sourceWidth"], json!(3000), "{json}");
        assert_eq!(json["reencode"]["sentWidth"], json!(2048), "{json}");
        assert_eq!(json["reencode"]["jpegQuality"], json!(85), "{json}");
        assert_eq!(
            json["reencode"]["sourceSha256"],
            json!("sha256:file"),
            "{json}"
        );
    }
}

#[cfg(test)]
mod quote_tests {
    use super::*;

    /// The shape the field reported: a check that prints one block per artifact — three
    /// documents, each with many PASS lines — and the failing files last. The passing
    /// block of the first document is longer than the whole quote budget, so a plain head
    /// of the capture is nothing but passes.
    fn three_documents() -> String {
        let mut body = String::new();
        for index in 0..32 {
            body.push_str(&format!("B report {index}: section {index} PASS\n"));
        }
        body.push_str("E: sections 1-4 missing; b2 FAIL\n");
        body.push_str("C: citation 7 FAILED: source not answered\n");
        body
    }

    #[test]
    fn the_failing_documents_survive_a_passing_head() {
        let body = three_documents();
        // The bug, stated: the head of the capture says nothing about E or C.
        let head: String = body.chars().take(CAPTURE_QUOTE_LIMIT).collect();
        assert!(!head.contains("missing"), "{head}");
        assert!(!head.contains("citation 7"), "{head}");

        let quote = failure_focused_quote(&body, CAPTURE_QUOTE_LIMIT);
        assert!(
            quote.contains("E: sections 1-4 missing; b2 FAIL"),
            "the failing document is the finding: {quote}"
        );
        assert!(
            quote.contains("C: citation 7 FAILED"),
            "every failing document is the finding: {quote}"
        );
        // The budget is unchanged, and the passing lines still fill what the failing
        // ones leave.
        assert!(
            quote.chars().count() <= CAPTURE_QUOTE_LIMIT,
            "{} characters",
            quote.chars().count()
        );
        assert!(
            quote.contains("B report 0: section 0 PASS"),
            "a passing line is kept while the budget allows it: {quote}"
        );
    }

    #[test]
    fn a_capture_that_only_passes_is_not_filtered_to_nothing() {
        let body: String = (0..10)
            .map(|index| format!("check {index}: PASS\n"))
            .collect();
        let quote = failure_focused_quote(&body, CAPTURE_QUOTE_LIMIT);
        assert_eq!(
            quote, body,
            "a check that says only PASS still says something: {quote:?}"
        );
        assert!(!quote.trim().is_empty());
    }

    #[test]
    fn a_long_capture_without_a_marker_keeps_its_head() {
        let body: String = (0..400)
            .map(|index| format!("filler line {index} of a build log\n"))
            .collect();
        let quote = failure_focused_quote(&body, CAPTURE_QUOTE_LIMIT);
        let expected: String = body.chars().take(CAPTURE_QUOTE_LIMIT).collect();
        assert_eq!(
            quote, expected,
            "with nothing to aim at, the quote is the head it always was"
        );
        assert_eq!(quote.chars().count(), CAPTURE_QUOTE_LIMIT);
    }

    #[test]
    fn a_bounded_goal_keeps_the_opening_and_final_constraints() {
        let text = format!(
            "真实GI、丁达尔光、SSR、4K程序化材质、体积臭气、自然飞虫；{}水迹的分布和反射要真实可信。不能用任何网上的素材、模型、贴图，全部由你自己生成。",
            "体积光与飞虫细节；".repeat(30)
        );
        let bounded = bounded(&text, 240);
        assert!(bounded.contains("真实GI、丁达尔光、SSR"));
        assert!(bounded.contains("水迹的分布和反射要真实可信"));
        assert!(bounded.contains("不能用任何网上的素材、模型、贴图"));
        assert!(bounded.chars().count() <= 240);
    }

    /// The marker added for interpreter endings is the colon form, so a log that counts
    /// its own clean run still reads as a log with nothing wrong in it.
    #[test]
    fn a_log_that_only_counts_zero_errors_is_not_a_failure() {
        let body: String = (0..400)
            .map(|index| format!("chunk {index}: 0 errors, 0 warnings\n"))
            .collect();
        let quote = failure_focused_quote(&body, CAPTURE_QUOTE_LIMIT);
        let expected: String = body.chars().take(CAPTURE_QUOTE_LIMIT).collect();
        assert_eq!(quote, expected, "`0 errors` is not `error:`: {quote:?}");
    }

    #[test]
    fn the_failing_lines_are_reserved_before_any_passing_line() {
        let mut body: String = (0..40)
            .map(|index| format!("B report {index}: section PASS\n"))
            .collect();
        body.push_str("E: sections 1-4 missing\n");
        // A budget far smaller than the passing block: the failing line still gets in,
        // because it is placed before the filling pass, not after it.
        let quote = failure_focused_quote(&body, 60);
        assert!(
            quote.contains("sections 1-4 missing"),
            "priority is by content, not by position: {quote}"
        );
        assert!(
            quote.chars().count() <= 60,
            "{} characters",
            quote.chars().count()
        );
        assert!(
            quote.contains("left out"),
            "the model is told the quote was trimmed: {quote}"
        );
    }

    #[test]
    fn a_line_next_to_a_failure_is_kept_as_its_context() {
        let body = "\
compile b2
  b2.tex:41: undefined control sequence
b2: FAILED
";
        let quote = failure_focused_quote(body, CAPTURE_QUOTE_LIMIT);
        assert!(quote.contains("b2: FAILED"), "{quote}");
        assert!(
            quote.contains("b2.tex:41: undefined control sequence"),
            "the cause sits on the line before the verdict: {quote}"
        );
    }

    #[test]
    fn a_failing_line_too_long_for_the_budget_is_still_its_own_head() {
        let body = format!("X: {} FAIL", "detail ".repeat(150));
        let quote = failure_focused_quote(&body, 100);
        assert_eq!(quote.chars().count(), 100, "{quote}");
        assert!(quote.contains("X: detail"), "{quote}");
    }

    /// The shape the field reported: `python -m pytest` refused to start, so every frame
    /// on screen is `runpy`/pytest machinery and the line that names the cause — the
    /// exception — is the last one. Longer than the whole quote, so a plain head of it is
    /// frames and nothing else.
    fn python_startup_traceback(exception: &str) -> String {
        let site = r"C:\Users\me\AppData\Roaming\Python\Python313\site-packages";
        let pytest_main = format!(r"{site}\pytest\__main__.py");
        let pytest_config = format!(r"{site}\_pytest\config\__init__.py");
        let pluggy_manager = format!(r"{site}\pluggy\_manager.py");
        let importlib_metadata = format!(r"{site}\importlib\metadata\__init__.py");
        let importlib_init = format!(r"{site}\importlib\__init__.py");
        let pytest_asyncio = format!(r"{site}\pytest_asyncio\plugin.py");
        let frames: [(&str, u32, &str, &str); 22] = [
            (
                "<frozen runpy>",
                198,
                "_run_module_as_main",
                "code = _run_code(code, main_globals, None,",
            ),
            ("<frozen runpy>", 88, "_run_code", "exec(code, run_globals)"),
            (
                pytest_main.as_str(),
                5,
                "<module>",
                "raise SystemExit(pytest.console_main())",
            ),
            (pytest_main.as_str(), 5, "console_main", "code = main()"),
            (
                pytest_config.as_str(),
                192,
                "main",
                "config = _prepareconfig(args, None)",
            ),
            (
                pytest_config.as_str(),
                203,
                "_prepareconfig",
                "config = pluginmanager.hook.pytest_cmdline_parse(",
            ),
            (
                pytest_config.as_str(),
                228,
                "pytest_cmdline_parse",
                "self.parse(args)",
            ),
            (
                pytest_config.as_str(),
                264,
                "parse",
                "self._preparse(args, addopts=addopts)",
            ),
            (
                pytest_config.as_str(),
                380,
                "_preparse",
                r#"self.pluginmanager.load_setuptools_entrypoints("pytest11")"#,
            ),
            (
                pluggy_manager.as_str(),
                420,
                "load_setuptools_entrypoints",
                "plugin = ep.load()",
            ),
            (
                importlib_metadata.as_str(),
                179,
                "load",
                "module = import_module(match.group('module'))",
            ),
            (
                importlib_init.as_str(),
                90,
                "import_module",
                "return _bootstrap._gcd_import(name[level:], package, level)",
            ),
            (
                "<frozen importlib._bootstrap>",
                1387,
                "_gcd_import",
                "return _find_and_load(name, _gcd_import)",
            ),
            (
                "<frozen importlib._bootstrap>",
                1360,
                "_find_and_load",
                "module = _find_and_load_unlocked(name, import_)",
            ),
            (
                "<frozen importlib._bootstrap>",
                1331,
                "_find_and_load_unlocked",
                "spec.loader.exec_module(module)",
            ),
            (
                "<frozen importlib._bootstrap>",
                935,
                "_load_unlocked",
                "return module",
            ),
            (
                "<frozen importlib._bootstrap_external>",
                995,
                "exec_module",
                "exec(code, module.__dict__)",
            ),
            (
                "<frozen importlib._bootstrap_external>",
                1046,
                "exec_module",
                "spec.loader.exec_module(module)",
            ),
            (
                "<frozen importlib._bootstrap>",
                488,
                "_call_with_frames_removed",
                "exec(code, module.__dict__)",
            ),
            (
                "<frozen importlib._bootstrap>",
                1178,
                "_exec_module",
                "_load_unlocked(spec)",
            ),
            (
                "<frozen importlib._bootstrap>",
                1331,
                "_find_and_load_unlocked",
                "spec.loader.exec_module(module)",
            ),
            (
                pytest_asyncio.as_str(),
                12,
                "<module>",
                "from . import fixtures",
            ),
        ];
        let mut body = String::from("Traceback (most recent call last):\n");
        for (file, line, func, source) in frames {
            body.push_str(&format!("  File \"{file}\", line {line}, in {func}\n"));
            body.push_str(&format!("    {source}\n"));
        }
        body.push_str(exception);
        body.push('\n');
        body
    }

    /// The bug the field reported: every kept frame is pytest start-up, and the exception
    /// that names the cause is past the end of the quote — four follow-ups could not act
    /// on it. The exception signature has to be inside the same budget.
    #[test]
    fn a_python_traceback_keeps_the_exception_a_plain_head_lost() {
        let body = python_startup_traceback(
            "ModuleNotFoundError: No module named 'pytest_asyncio.fixtures'",
        );
        // The bug, stated: the head of the capture is frames, and the cause is not in it.
        let head: String = body.chars().take(CAPTURE_QUOTE_LIMIT).collect();
        assert!(!head.contains("ModuleNotFoundError"), "{head}");

        let quote = failure_focused_quote(&body, CAPTURE_QUOTE_LIMIT);
        assert!(
            quote.contains("ModuleNotFoundError: No module named 'pytest_asyncio.fixtures'"),
            "the exception is the finding: {quote}"
        );
        assert!(
            quote.contains("Traceback (most recent call last):"),
            "the line the failure starts at is kept as well, not traded for the tail: {quote}"
        );
        assert!(
            quote.chars().count() <= CAPTURE_QUOTE_LIMIT,
            "{} characters",
            quote.chars().count()
        );
    }

    /// An ending that carries no failure word at all: the cause is named by the exception
    /// line, and that line is the last one. A chooser that only aims at markers can keep
    /// the traceback header and still lose the answer.
    #[test]
    fn an_ending_without_a_failure_word_is_kept_as_the_last_word() {
        let body = python_startup_traceback("SystemExit: 2");
        let head: String = body.chars().take(CAPTURE_QUOTE_LIMIT).collect();
        // `SystemExit` appears inside a frame's source line; the exception line is what
        // the head must not reach.
        assert!(!head.lines().any(|line| line == "SystemExit: 2"), "{head}");

        let quote = failure_focused_quote(&body, CAPTURE_QUOTE_LIMIT);
        assert!(
            quote.contains("SystemExit: 2"),
            "the ending says what happened, even without a marker: {quote}"
        );
        assert!(
            quote.contains("Traceback (most recent call last):"),
            "{quote}"
        );
        assert!(
            quote.chars().count() <= CAPTURE_QUOTE_LIMIT,
            "{} characters",
            quote.chars().count()
        );
    }

    /// The other direction: a failing line at the head is not traded away for the ending.
    /// A build log that says FAIL on its first line and then chatters for thousands of
    /// characters still quotes its failure.
    #[test]
    fn a_failing_line_at_the_head_survives_a_long_passing_tail() {
        let mut body = String::from("E: sections 1-4 missing; b2 FAIL\n");
        for index in 0..200 {
            body.push_str(&format!("B report {index}: section {index} PASS\n"));
        }
        body.push_str("done: 200 documents checked\n");
        let quote = failure_focused_quote(&body, CAPTURE_QUOTE_LIMIT);
        assert!(
            quote.contains("E: sections 1-4 missing; b2 FAIL"),
            "the failing line is the finding: {quote}"
        );
        assert!(
            quote.contains("done: 200 documents checked"),
            "the ending is kept as well: {quote}"
        );
        assert!(
            quote.chars().count() <= CAPTURE_QUOTE_LIMIT,
            "{} characters",
            quote.chars().count()
        );
    }

    /// The ending is cut in characters, not bytes: a multi-byte message at the end of a
    /// traceback survives whole.
    #[test]
    fn a_multibyte_ending_is_kept_whole() {
        let body = python_startup_traceback("ValueError: 配置项 pricing.tax_rate 的类型不对");
        let quote = failure_focused_quote(&body, CAPTURE_QUOTE_LIMIT);
        assert!(
            quote.contains("ValueError: 配置项 pricing.tax_rate 的类型不对"),
            "{quote}"
        );
        assert!(
            quote.chars().count() <= CAPTURE_QUOTE_LIMIT,
            "{} characters",
            quote.chars().count()
        );
    }

    #[test]
    fn an_empty_capture_yields_an_empty_quote() {
        assert_eq!(failure_focused_quote("", CAPTURE_QUOTE_LIMIT), "");
        // A capture that is only line endings has no lines to aim at either.
        assert!(failure_focused_quote("\n\n", CAPTURE_QUOTE_LIMIT)
            .trim()
            .is_empty());
    }
}

#[cfg(test)]
mod cancel_resolution_tests {
    use crate::runner::{cancel_attribution, OperationLedger};
    use pet_kernel::event::{EffectClass, Outcome, PairState};
    use serde_json::json;

    fn ledger_entry(
        ledger: &mut OperationLedger,
        operation_id: &str,
        outcome: Option<Outcome>,
        digest: Option<&str>,
        started: bool,
        quiescent: Option<bool>,
    ) {
        ledger.dispatch(operation_id, "test.tool", EffectClass::Execute, None);
        if started {
            ledger.crossed_execute_barrier(operation_id);
        }
        if let Some(outcome) = outcome {
            ledger.commit(
                operation_id,
                outcome,
                if matches!(outcome, Outcome::OutcomeUnknown) {
                    PairState::AuditOnly
                } else {
                    PairState::Paired
                },
                None,
                None,
                None,
                digest.map(str::to_string),
                quiescent,
            );
        }
    }

    #[test]
    fn succeeded_facts_encode_operation_id_exactly_once() {
        let digest = format!("sha256:{}", "c".repeat(64));
        assert_eq!(
            crate::succeeded_fact("operation:turn-x-1-42", &digest),
            format!("operation:turn-x-1-42:succeeded:{digest}")
        );
        assert_eq!(
            crate::succeeded_fact("bare-suffix-1", &digest),
            format!("operation:bare-suffix-1:succeeded:{digest}")
        );
        let mut ledger = OperationLedger::default();
        ledger_entry(
            &mut ledger,
            "operation:turn-x-1-42",
            Some(Outcome::Succeeded),
            Some(&digest),
            true,
            Some(true),
        );
        let facts = ledger.facts();
        assert_eq!(
            facts,
            vec![format!("operation:turn-x-1-42:succeeded:{digest}")]
        );
        assert!(
            facts.iter().all(|f| !f.contains("operation:operation:")),
            "fact string must carry operation: prefix exactly once: {facts:?}"
        );
    }

    /// Only a committed success with a digest is a fact: a failure, an unknown result
    /// and a result with no readable digest are all excluded, and the exclusion is by
    /// the record's own outcome rather than by what the tool said about itself.
    #[test]
    fn only_a_committed_success_with_a_digest_becomes_a_fact() {
        let mut ledger = OperationLedger::default();
        let digest = format!("sha256:{}", "a".repeat(64));
        ledger_entry(
            &mut ledger,
            "operation:t-1",
            Some(Outcome::Succeeded),
            Some(&digest),
            true,
            Some(true),
        );
        ledger_entry(
            &mut ledger,
            "operation:t-2",
            Some(Outcome::Failed),
            Some(&format!("sha256:{}", "b".repeat(64))),
            true,
            Some(true),
        );
        ledger_entry(
            &mut ledger,
            "operation:t-3",
            Some(Outcome::OutcomeUnknown),
            Some(&format!("sha256:{}", "c".repeat(64))),
            true,
            Some(true),
        );
        ledger_entry(
            &mut ledger,
            "operation:t-4",
            Some(Outcome::Succeeded),
            None,
            true,
            Some(true),
        );

        assert_eq!(
            ledger.facts(),
            vec![format!("operation:t-1:succeeded:{digest}")]
        );
    }

    /// Two operations that produced identical result bytes are two facts: the fact
    /// names the operation, so one operation's result can never answer for another's.
    /// The order is byte order, which is not the order the numbers were dispatched in.
    #[test]
    fn two_operations_are_two_facts_and_nothing_is_merged() {
        let mut ledger = OperationLedger::default();
        let digest = format!("sha256:{}", "d".repeat(64));
        ledger_entry(
            &mut ledger,
            "operation:a-2",
            Some(Outcome::Succeeded),
            Some(&digest),
            true,
            Some(true),
        );
        ledger_entry(
            &mut ledger,
            "operation:a-10",
            Some(Outcome::Succeeded),
            Some(&digest),
            true,
            Some(true),
        );

        let facts = ledger.facts();
        assert_eq!(facts.len(), 2, "different operations are never merged");
        assert_eq!(
            facts,
            vec![
                format!("operation:a-10:succeeded:{digest}"),
                format!("operation:a-2:succeeded:{digest}"),
            ],
            "byte order puts a-10 before a-2"
        );
    }

    /// A fact string that is byte-identical to another appears once. This is the only
    /// case where two entries may collapse, and it is a duplicate, not a merge.
    #[test]
    fn byte_identical_facts_collapse_to_one() {
        let mut ledger = OperationLedger::default();
        let digest = format!("sha256:{}", "e".repeat(64));
        ledger_entry(
            &mut ledger,
            "operation:dup-1",
            Some(Outcome::Succeeded),
            Some(&digest),
            true,
            Some(true),
        );
        // The same operation id and digest recorded twice: the fact is one string.
        ledger_entry(
            &mut ledger,
            "operation:dup-1",
            Some(Outcome::Succeeded),
            Some(&digest),
            true,
            Some(true),
        );
        assert_eq!(ledger.facts().len(), 1);
    }

    /// A tool nobody proved stopped is not quiescent and keeps its hold on the branch,
    /// and the turn-level answer follows every operation, not the first one.
    #[test]
    fn an_unproven_stop_keeps_the_branch_lease() {
        let mut ledger = OperationLedger::default();
        ledger_entry(
            &mut ledger,
            "operation:u-1",
            Some(Outcome::Succeeded),
            Some(&format!("sha256:{}", "f".repeat(64))),
            true,
            Some(true),
        );
        ledger_entry(
            &mut ledger,
            "operation:u-2",
            Some(Outcome::OutcomeUnknown),
            None,
            true,
            Some(false),
        );
        let resolutions = ledger.resolutions();
        assert_eq!(resolutions.len(), 2);
        let unproven = resolutions
            .iter()
            .find(|resolution| resolution["operationId"] == json!("operation:u-2"))
            .expect("the second operation resolves");
        assert_eq!(unproven["toolState"], json!("started_uncooperative"));
        assert_eq!(unproven["executionQuiescent"], json!(false));
        assert_eq!(unproven["leaseReleased"], json!(false));
        assert_eq!(unproven["reconcileRequired"], json!(true));
        assert!(!ledger.execution_quiescent());
        assert!(ledger.side_effect_unknown());
    }

    /// A tool that reported it finished is attested stopped even though nothing was
    /// committed: quiescence and "the effect is known" are different questions.
    #[test]
    fn a_finished_tool_is_quiescent_with_an_unknown_effect() {
        let mut ledger = OperationLedger::default();
        ledger_entry(
            &mut ledger,
            "operation:q-1",
            Some(Outcome::OutcomeUnknown),
            None,
            true,
            Some(true),
        );
        let resolutions = ledger.resolutions();
        assert_eq!(resolutions[0]["toolState"], json!("completed_uncommitted"));
        assert_eq!(resolutions[0]["pairState"], json!("audit_only"));
        assert_eq!(resolutions[0]["executionQuiescent"], json!(true));
        assert_eq!(resolutions[0]["leaseReleased"], json!(true));
        assert_eq!(resolutions[0]["sideEffectUnknown"], json!(true));
        assert_eq!(resolutions[0]["reconcileRequired"], json!(true));
        assert!(ledger.execution_quiescent());
        assert!(ledger.side_effect_unknown());
    }

    /// An operation that was dispatched and never closed cannot claim anything: it is
    /// the conservative "not attested stopped" state, and it is never a fact.
    #[test]
    fn a_dispatched_operation_with_no_result_is_never_quiescent() {
        let mut ledger = OperationLedger::default();
        ledger_entry(&mut ledger, "operation:n-1", None, None, true, None);
        let resolutions = ledger.resolutions();
        assert_eq!(resolutions[0]["toolState"], json!("started_uncooperative"));
        assert_eq!(resolutions[0]["outcome"], json!("outcome_unknown"));
        assert_eq!(resolutions[0]["executionQuiescent"], json!(false));
        assert_eq!(resolutions[0]["leaseReleased"], json!(false));
        assert!(ledger.facts().is_empty());
        assert!(ledger.side_effect_unknown());
    }

    /// An empty resolution list may not answer `all(empty)`: that is only honest when
    /// the ledger really never dispatched an operation. Once one was dispatched, a list
    /// that no longer covers it is an unproven stop, so quiescence is false even though
    /// the conjunction over the remaining entries is trivially true.
    #[test]
    fn an_empty_resolution_list_does_not_borrow_quiescence() {
        let empty = OperationLedger::default();
        assert!(
            empty.execution_quiescent(),
            "nothing was dispatched: no execution exists to still be running"
        );

        // A dispatch that left no entry: either a defect in the ledger or a record
        // assembled around it. The conjunction over nothing must not answer for it.
        let mut gap = OperationLedger::default();
        gap.dispatch("operation:gone-1", "test.tool", EffectClass::Execute, None);
        gap.entries.clear();
        assert!(
            !gap.execution_quiescent(),
            "a dispatched operation with no resolution is not an attested stop"
        );
    }

    /// The cancel vocabulary comes from the contract, and only the reason that means
    /// "the owner is going away" is unattestable.
    #[test]
    fn only_owner_destroy_is_unattested() {
        assert_eq!(cancel_attribution("user_stop"), ("user_stop", "user", true));
        assert_eq!(
            cancel_attribution("parent_cancel"),
            ("parent_cancel", "parent_turn", true)
        );
        assert_eq!(
            cancel_attribution("system_timeout"),
            ("system_timeout", "watchdog", true)
        );
        assert_eq!(
            cancel_attribution("owner_destroy"),
            ("owner_destroy", "owner_process", false)
        );
        assert_eq!(
            cancel_attribution("owner_shutdown"),
            ("owner_destroy", "owner_process", false)
        );
        // A reason this build does not know is a stop by the caller, which is the
        // reading the terminal already takes.
        assert_eq!(
            cancel_attribution("something_else"),
            ("user_stop", "user", true)
        );
    }
}

#[cfg(test)]
mod durable_artifacts_tests {
    use crate::runner::durable_artifact_summary;
    use pet_kernel::artifacts::{
        WorkspaceChanges, WorkspaceFileFingerprint, WorkspaceScanSummary, WORKSPACE_CHANGES_VERSION,
    };
    use pet_kernel::event::{
        EffectClass, ToolArtifactDropped, ToolArtifactSummary, TOOL_ARTIFACTS_ENTRY_COST,
        TOOL_ARTIFACTS_MAX_BYTES, TOOL_ARTIFACTS_MAX_ENTRIES, TOOL_ARTIFACTS_VERSION,
    };
    use serde_json::Value;

    fn scan_summary(files: usize, truncated: bool) -> WorkspaceScanSummary {
        WorkspaceScanSummary {
            files,
            bytes: files as u64 * 12,
            truncated,
            refused: 0,
            duration_ms: 3,
        }
    }

    fn changes_with(added: usize, complete: bool) -> WorkspaceChanges {
        WorkspaceChanges {
            version: WORKSPACE_CHANGES_VERSION.to_string(),
            tool: "exec.run".to_string(),
            operation_id: "operation:o1".to_string(),
            root: "D:/ws".to_string(),
            before: scan_summary(0, !complete),
            after: scan_summary(added, !complete),
            added: (0..added)
                .map(|index| WorkspaceFileFingerprint {
                    path: format!("D:/ws/out-{index:04}.txt"),
                    sha256: format!("sha256:{index:064x}"),
                    bytes: 12,
                })
                .collect(),
            modified: vec![],
            removed: vec![],
            refused: vec![],
            complete,
        }
    }

    /// The details the tool actually hands over, built the way `exec.run` builds them.
    fn details(changes: &WorkspaceChanges) -> Value {
        serde_json::json!({
            pet_kernel::artifacts::WORKSPACE_CHANGES_KEY: serde_json::to_value(changes)
                .expect("the block serializes"),
        })
    }

    fn fold(effect: EffectClass, changes: &WorkspaceChanges) -> Option<ToolArtifactSummary> {
        durable_artifact_summary(effect, Some(&details(changes)))
    }

    /// Who may carry the block: an execution whose effect class can change the workspace,
    /// and only that. A read-only call that somehow reported the same scan contributes
    /// nothing, and a write that reported no scan states nothing rather than an empty set —
    /// "no attribution was recorded" and "nothing changed" stay different facts.
    #[test]
    fn only_an_effect_that_can_change_the_workspace_is_attributed() {
        let changes = changes_with(1, true);
        let summary = fold(EffectClass::Execute, &changes).expect("an execution is attributed");
        assert_eq!(summary.version, TOOL_ARTIFACTS_VERSION);
        assert_eq!(summary.added.len(), 1);
        assert_eq!(summary.added[0].path, "D:/ws/out-0000.txt");
        assert_eq!(summary.added[0].sha256, format!("sha256:{:064x}", 0));
        assert_eq!(summary.added[0].bytes, 12);
        assert!(summary.complete, "one file, complete scan, nothing cut");
        assert_eq!(summary.dropped, ToolArtifactDropped::default());
        assert!(!summary.changed_nothing());

        for effect in [
            EffectClass::Read,
            EffectClass::Network,
            EffectClass::Desktop,
        ] {
            assert!(
                fold(effect, &changes).is_none(),
                "{effect:?} cannot change the workspace, so it cannot be attributed"
            );
        }
        assert!(
            durable_artifact_summary(EffectClass::Write, None).is_none(),
            "a write that reported no scan has no fact to state"
        );
    }

    /// A block cut by its bounds is never silent: the lists are a prefix, the loss is
    /// counted per list, and `complete` goes false while `sourceComplete` still says what
    /// the execution's own scan said — two different losses, not one boolean.
    #[test]
    fn a_block_cut_by_its_bounds_counts_what_it_lost() {
        let changes = changes_with(TOOL_ARTIFACTS_MAX_ENTRIES + 6, true);
        let summary = fold(EffectClass::Execute, &changes).expect("an execution is attributed");
        assert_eq!(summary.added.len(), TOOL_ARTIFACTS_MAX_ENTRIES);
        assert_eq!(summary.dropped.added, 6);
        assert!(summary.dropped.any());
        assert!(
            !summary.complete,
            "a cut record is not the whole difference"
        );
        assert!(
            summary.source_complete,
            "the cut was this record's, not the scan's"
        );
        assert_eq!(
            summary.added.last().map(|entry| entry.path.as_str()),
            Some(format!("D:/ws/out-{:04}.txt", TOOL_ARTIFACTS_MAX_ENTRIES - 1).as_str()),
            "the kept entries are a prefix in path order, never a sample"
        );
    }

    /// A scan the execution itself cut short is a fact about the workspace, so it travels
    /// as one: `complete` is false with nothing dropped, which a reader can tell apart from
    /// the bound-cut block above.
    #[test]
    fn a_cut_scan_is_not_a_complete_record_even_with_nothing_dropped() {
        let changes = changes_with(2, false);
        let summary = fold(EffectClass::Execute, &changes).expect("an execution is attributed");
        assert_eq!(summary.added.len(), 2);
        assert!(!summary.complete);
        assert!(!summary.source_complete);
        assert!(!summary.dropped.any());
    }

    /// The byte bound is a second, independent ceiling: a list of short paths can still be
    /// cut when the paths are long, and the same accounting applies. Paths sit just under
    /// the per-path cap, so the budget runs out before the entry count does — which is what
    /// makes this a test of the byte bound rather than a second test of the entry bound.
    #[test]
    fn the_byte_bound_cuts_before_the_entry_bound() {
        let mut changes = changes_with(0, true);
        changes.added = (0..60)
            .map(|index| WorkspaceFileFingerprint {
                path: format!("D:/ws/{}{index:04}.txt", "a".repeat(486)),
                sha256: format!("sha256:{index:064x}"),
                bytes: 12,
            })
            .collect();
        let summary = fold(EffectClass::Execute, &changes).expect("an execution is attributed");
        assert!(
            summary.added.len() < TOOL_ARTIFACTS_MAX_ENTRIES,
            "the byte bound has to bite before the entry bound here: {} kept",
            summary.added.len()
        );
        assert_eq!(
            summary.dropped.added,
            60 - summary.added.len(),
            "every entry the byte bound left out is counted"
        );
        assert!(!summary.complete);
        let spent: usize = summary
            .added
            .iter()
            .map(|entry| entry.path.chars().count() + TOOL_ARTIFACTS_ENTRY_COST)
            .sum();
        assert!(
            spent <= TOOL_ARTIFACTS_MAX_BYTES,
            "the block must not exceed its own byte budget: {spent}"
        );
    }
}

#[cfg(test)]
mod wall_clock_statement_tests {
    use super::*;

    /// A number in the budget is not a statement; the flag is. A top-up adds to the default
    /// (that is exactly what `BudgetConfig::topped_up` does), and it must not turn a turn that
    /// never stated a wall clock into one bounded by "default + grant".
    #[test]
    fn only_an_explicit_statement_bounds_a_turn() {
        let mut config = LoopConfig::default();
        assert_eq!(
            config.wall_clock_limit_ms(),
            None,
            "the build default is not a total"
        );

        config.budget.max_wall_clock_ms += 600_000;
        assert_eq!(
            config.wall_clock_limit_ms(),
            None,
            "a top-up must not turn the build default into a ceiling nobody stated"
        );

        config.wall_clock_explicit = true;
        assert_eq!(
            config.wall_clock_limit_ms(),
            Some(config.budget.max_wall_clock_ms),
            "a stated number is the bound, including one a top-up raised"
        );

        // The modes that suppress an unstated total keep doing so; an explicit statement wins.
        let mut checkpoints = LoopConfig {
            turn_checkpoints: true,
            ..Default::default()
        };
        assert_eq!(checkpoints.wall_clock_limit_ms(), None);
        checkpoints.wall_clock_explicit = true;
        assert_eq!(
            checkpoints.wall_clock_limit_ms(),
            Some(DEFAULT_MAX_WALL_CLOCK_MS)
        );
    }
}

#[cfg(test)]
mod request_limit_tests {
    use super::*;

    #[test]
    fn the_request_ceiling_is_optional_and_only_explicit_when_stated() {
        let config = LoopConfig::default();
        assert_eq!(config.request_limit(), None);
        assert_eq!(BudgetConfig::default().max_model_requests, None);

        let mut explicit = LoopConfig {
            request_limit_explicit: true,
            ..LoopConfig::default()
        };
        explicit.budget.max_model_requests = Some(7);
        assert_eq!(explicit.request_limit(), Some(7));

        let mut checkpoints = LoopConfig {
            turn_checkpoints: true,
            ..LoopConfig::default()
        };
        checkpoints.budget.max_model_requests = Some(12);
        assert_eq!(
            checkpoints.request_limit(),
            Some(12),
            "turn checkpoints do not disable an explicit request ceiling"
        );

        let resource = LoopConfig {
            resource_budget: true,
            ..LoopConfig::default()
        };
        assert_eq!(resource.request_limit(), None);

        // A top-up extends an explicit ceiling; a round without one keeps none.
        let grant = BudgetTopUpGrant {
            root_turn_id: "turn:t1".into(),
            stopped_turn_id: "turn:t1".into(),
            granted_turn_id: "turn:t2".into(),
            requested_by: BUDGET_TOP_UP_REQUESTED_BY.into(),
            granted_at: "2026-01-01T00:00:00.000Z".into(),
            requests: BUDGET_TOP_UP_REQUESTS,
            wall_clock_ms: BUDGET_TOP_UP_WALL_CLOCK_MS,
            max_model_requests_before: Some(32),
            max_model_requests_after: Some(40),
            max_wall_clock_ms_before: DEFAULT_MAX_WALL_CLOCK_MS,
            max_wall_clock_ms_after: DEFAULT_MAX_WALL_CLOCK_MS + BUDGET_TOP_UP_WALL_CLOCK_MS,
        };
        let explicit_budget = BudgetConfig {
            max_model_requests: Some(32),
            ..BudgetConfig::default()
        };
        let topped = LoopConfig {
            budget: explicit_budget.topped_up(&grant),
            request_limit_explicit: true,
            ..LoopConfig::default()
        };
        assert_eq!(topped.request_limit(), Some(40));

        let unlimited = LoopConfig {
            budget: BudgetConfig::default().topped_up(&grant),
            ..LoopConfig::default()
        };
        assert_eq!(unlimited.request_limit(), None);
        assert_eq!(
            unlimited.budget.max_wall_clock_ms,
            DEFAULT_MAX_WALL_CLOCK_MS + BUDGET_TOP_UP_WALL_CLOCK_MS
        );
    }
}
