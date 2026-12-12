mod application;
mod checkpoint;
#[cfg(test)]
mod context_replay_tests;
pub use application::refresh_application_request;
mod context;
mod events;
mod finish;
pub(super) mod interrupted;
mod model;
mod refusals;
mod state;
mod tool_call;
mod turn;

pub use context::NEXT_SHRINK_PERCENTS;
pub(crate) use finish::cancel_attribution;
pub use state::{ContextMemory, CONTEXT_MEMORY_SESSIONS, TOOL_CATALOG_LINE_CHARS};
#[cfg(test)]
pub(crate) use tool_call::durable_artifact_summary;
pub use tool_call::{effect_needs_approval, target_is_known, version_state_name};

use self::state::{DisplayRevisions, ToolCatalog};
pub(crate) use self::tool_call::OperationLedger;
use self::tool_call::RejectedCall;
use crate::attachments::LoadedImage;
use crate::brokers::QuestionBroker;
use crate::snapshot::EffectiveRuntimeSnapshot;
use crate::usage::RequestUsageRecord;
use crate::{progress, readout};
use crate::{LoopConfig, TurnControl, TurnRequest};
use pet_kernel::artifacts::ArtifactEntry;
use pet_kernel::event::{DeliveryPayload, Verdict};
use pet_kernel::ports::{
    MemoryInjection, MemorySource, Provider, ToolDeclaration, ToolMediaFact, ToolRegistry, Verifier,
};
use pet_kernel::question::QuestionAnswer;
use pet_kernel::Identity;
use pet_permission::PolicyConfig;
use pet_store::Store;
use std::sync::Arc;
use tokio::time::Instant;

// ---------------------------------------------------------------------------
// The runner
// ---------------------------------------------------------------------------

/// Where "the policy right now" comes from, for the two moments that must not use a
/// stale copy: the dispatch of a call, and the instant before a side effect starts.
///
/// Plan D1's rule is two-sided and this trait carries both halves. **A revocation is
/// immediate**: a save that narrows what may run must refuse a call that a moment earlier
/// would have been allowed, including one a human already approved — an old approval
/// cannot cover a new revocation. **An authorization is not retroactive**: a save that
/// widens must not pour new tools into a turn that already started, so the turn's
/// declarations stay what they were, and a call to a tool the turn never offered is
/// refused even if the live policy would now allow it.
///
/// `None` on [`TurnRunner`] means nobody can change policy under this process, and the
/// policy the runner was built with *is* the current policy — the behaviour every
/// deployment had before this trait existed.
pub trait LivePolicy: Send + Sync {
    /// The policy generation in force at this moment.
    fn policy_now(&self) -> PolicyConfig;
}

/// Whether **plan mode** is on for one session, asked per turn rather than per process.
///
/// Plan mode is a statement the user can flip between two turns of the same process, so it
/// cannot be a launch flag (that is [`PolicyConfig::exec_tier`]'s shape) and it must not be
/// a persisted preference (a crash mid-plan would leave the machine read-only). The
/// product states it with each submission and the host keeps the answer here; the loop
/// asks this trait, once per turn, and narrows the policy it is about to dispatch under.
///
/// `None` on [`TurnRunner`] means nobody can turn plan mode on, which is every deployment
/// that never had it — the policy stays exactly the one read from the live source.
pub trait PlanSource: Send + Sync {
    /// Whether the session is in plan mode right now.
    fn plan_mode(&self, session_id: &str) -> bool;
}

#[derive(Default)]
pub(super) struct RejectionReplay {
    replayed: usize,
}

impl RejectionReplay {
    fn append_to(
        &self,
        calls: &[RejectedCall],
        messages: &mut Vec<pet_kernel::ports::ChatMessage>,
    ) {
        use pet_kernel::ports::{ChatMessage, Role, WireToolCall};
        for rejected in calls.get(self.replayed..).unwrap_or_default() {
            messages.push(ChatMessage::new(Role::Assistant, "").with_tool_calls(vec![
                WireToolCall {
                    id: rejected.operation_id.clone(),
                    name: rejected.tool_name.clone(),
                    arguments: rejected.arguments.clone(),
                },
            ]));
            messages.push(
                ChatMessage::new(Role::Tool, rejected.answer.clone())
                    .answering(rejected.operation_id.clone()),
            );
        }
    }

    fn note_dispatch(&mut self, calls: &[RejectedCall], dispatched: bool) {
        if dispatched {
            self.replayed = calls.len();
        }
    }
}

/// The snapshot a turn starts with, plus the reason it is not the stored one when that
/// could not be built.
struct TurnSnapshot {
    snapshot: EffectiveRuntimeSnapshot,
    degraded: Option<String>,
}

/// Where the snapshot governing a turn comes from.
///
/// `pet-harness` answers it from the stored configuration documents, using the same call
/// that answers `runtime.describe` — so the panel's snapshot and the turn's snapshot are
/// one object rather than two constructions that usually agree. `None` means the loop
/// builds the snapshot from what it holds by value (policy, tool table, its own mode),
/// which is what a bare `TurnRunner` has always had.
pub trait RuntimeSnapshotSource: Send + Sync {
    /// `tools` is the runner's own registry, handed in rather than rebuilt: the snapshot
    /// must describe the table this turn will resolve names through, not a second copy of
    /// it that happens to be equal today.
    fn snapshot_for_turn(
        &self,
        session_id: Option<&str>,
        tools: &ToolRegistry,
    ) -> Result<EffectiveRuntimeSnapshot, String>;
}

pub struct TurnRunner {
    store: Store,
    provider: Arc<dyn Provider>,
    tools: ToolRegistry,
    policy: PolicyConfig,
    verifier: Arc<dyn Verifier>,
    /// The verifier behind `verifySpec {mode: "artifacts"}`. Separate from `verifier`
    /// because the two answer different questions from different inputs: a command check
    /// is given the submission's argv, an artifacts check is given the turn's own writes.
    artifact_verifier: Arc<dyn Verifier>,
    config: LoopConfig,
    request_limit: Option<u64>,
    /// What this process has already been told "yes" to (F4), keyed by tool, implementation
    /// version, target prefix and policy generation.
    ///
    /// **In memory, and therefore session-scoped**: a restart ends every grant and the next
    /// identical call asks again. That is the honest boundary rather than a gap — a grant is
    /// the residue of one answer, and a store that outlived the process would let an answer
    /// given in one session authorize a call in another. The three bounds that do survive a
    /// restart do not need the store either: a narrowed policy moves the revision (layer B
    /// drops the grant), an explicit "no" drops the tool's grants below, and the loop's own
    /// TTL ends the rest.
    grants: std::sync::Mutex<pet_permission::SessionGrantLedger>,
    /// How long one issued grant stands (see [`pet_permission::SESSION_GRANT_TTL_MS`]).
    session_grant_ttl_ms: u64,
    /// When set, each turn's declarations and capability section come from here.
    snapshot_source: Option<Arc<dyn RuntimeSnapshotSource>>,
    /// When set, the dispatch reads the live policy instead of the frozen copy.
    live_policy: Option<Arc<dyn LivePolicy>>,
    /// Whether the session the turn belongs to is in plan mode (H0-W76). Asked once per
    /// turn, right where the turn's policy is decided, and it can only narrow.
    plan_source: Option<Arc<dyn PlanSource>>,
    /// Who can put the model's questions to a person. Default is nobody, and nobody means
    /// the turn is told `unavailable` immediately rather than waiting for a person who is
    /// not there.
    questions: Arc<dyn QuestionBroker>,
    /// When set, what the assistant remembers is injected into each turn's system message.
    ///
    /// `None` means this deployment serves no memory, which is a different fact from "there
    /// is nothing remembered": the first adds no section at all.
    memory: Option<Arc<dyn MemorySource>>,
    rewind: Option<Arc<dyn pet_kernel::ports::RewindPort>>,
    /// When set, a parent turn's already-finished child results are folded into its next
    /// request (§16.3 T2).
    ///
    /// `None` means this deployment runs no subtasks. The loop does not query the task
    /// store and does not know what a `taskId` is: the source decides which results are
    /// eligible, renders them, and records acceptance — the same division memory already
    /// uses, for the same reason (what a model is told about a fact is part of the fact).
    children: Option<Arc<dyn pet_kernel::ports::ChildResultSource>>,
    /// The character slot a turn runs for, when the host has one. It is part of the memory
    /// scope and never something the model may name.
    memory_persona: Option<String>,
    /// The workspace this process was launched for, when the host named one.
    ///
    /// The turn's own snapshot is the authority on which workspace it belongs to; this is
    /// only what a process without a stored configuration has to offer. A turn that names a
    /// workspace wins, so a stored execution document is never overridden by a launch flag.
    memory_workspace: Option<String>,
    /// Where the last request of each conversation is remembered, so the first request of the
    /// next turn has something to compare its prefix against.
    ///
    /// Shared, because a `TurnRunner` is cheap and this process builds one per turn (the
    /// provider charges a per-turn pool): a field would be per-turn memory that remembers
    /// nothing. `None` is a runner nobody shares one with — a bare runner in a test, a child
    /// runner built without it — and then the first request of a turn simply makes no claim.
    context_memory: Option<Arc<ContextMemory>>,
}

struct TurnSession<'a> {
    runner: &'a TurnRunner,
    request: TurnRequest,
    application_source: Option<(serde_json::Value, String)>,
    user_intent: Option<pet_kernel::event::EventEnvelope>,
    application_rejections: application::Rejections,
    control: TurnControl,
    terminal_commit: Option<&'a crate::TerminalCommit>,
    terminal_sealed: bool,
    closing: Option<finish::ClosingFacts>,
    identity: Identity,
    /// What this turn may do, decided once, before anything was written or asked.
    ///
    /// Every reader goes through it: the `tools` array of each request, the capability
    /// section of the system prompt, and the digest written into each request's audit row.
    /// A second derivation of any of the three is the defect (A03/X14) this field removes.
    snapshot: EffectiveRuntimeSnapshot,
    turn_id: String,
    /// Child results the current round's request carries (§16.3 T2).
    ///
    /// Replaced by every assembly and reported to the source only once a request has
    /// actually been answered: an offer is not a delivery, and a failed request must be
    /// able to carry the same block again.
    pending_child_refs: Vec<String>,
    /// The environment line this turn's **next** request states (P2-3), or `None` when
    /// [`LoopConfig::environment_tail`] is off.
    ///
    /// Probed once per assembly, in [`TurnSession::build_context`], and appended by
    /// [`TurnSession::request_messages`] — the same division `pending_child_refs` uses above,
    /// and for the same reason: the block has to be *priced* before the request that carries it,
    /// so it is computed where the budget is decided rather than where the bytes are built.
    ///
    /// It is re-probed when something could have changed it — a tool whose effect class can
    /// change the workspace ran since the last probe — and reused otherwise. Both halves of
    /// that matter: a read-only round re-sends **byte-identical** text (a line that differs
    /// without a reason is a cache miss bought for nothing), and a round that wrote a file
    /// states the new state instead of the state from three requests ago. The position is
    /// what always stays fixed, whether or not the text moved.
    environment_line: Option<String>,
    /// Whether the workspace may have changed since [`TurnSession::environment_line`] was
    /// taken. Set by a workspace-changing execution, cleared by the probe.
    environment_stale: bool,
    turn_suffix: String,
    event_counter: u64,
    rounds: u64,
    model_calls: u64,
    display_revisions: DisplayRevisions,
    /// The id of the request this turn last made.
    ///
    /// `model_calls` is now a count of HTTP attempts (H0-A10), so it no longer derives
    /// the id of the logical request that owns a usage row: recomputing it after a retry
    /// would name a request nobody made. This is that id, set where the request is built.
    last_request_id: Option<String>,
    tool_executions: u64,
    /// The three bounded-failure dimensions of `contracts/budget.md` §3–§5, fed one
    /// settled tool step at a time. See [`progress`] for why these are not derived from
    /// the token/request ceilings: a turn can sit inside every spend ceiling while
    /// re-reading one file, and that turn is stuck, not thrifty.
    progress: progress::ProgressLedger,
    checkpoint_recovery: Option<(&'static str, u64)>,
    checkpoint_route: Option<(String, u64)>,
    /// The last stop checkpoint's reason when it could not reach an actionable decision.
    ///
    /// A checkpoint that blocks is a fact about the **stop gate**, not a verdict on the
    /// work: nothing declared a criterion and no verifier ran. The turn therefore keeps
    /// its delivered answer and is closed by the ordinary rules below; this note rides
    /// into the fifth state's `pendingItems` so the durable record still says why the
    /// gate did not clear instead of dropping it with the process.
    checkpoint_note: Option<String>,
    /// When this turn last added evidence, as epoch millis; `None` means it never has.
    /// `contracts/budget.md` §3 requires the field to be absent rather than zero in that
    /// case, because zero is a time, not "never".
    last_progress_at: Option<u64>,
    /// Monotonic across the whole turn, not per model response: a turn may answer
    /// with tools more than once, and `call_index` restarts at 0 each round, so using
    /// it here made the second round's first call reuse the first round's operation
    /// id (two different operations, one row in `operations`, one bucket in
    /// `events.operation_id`).
    operation_seq: u32,
    /// Tokens the provider reported, and tokens charged as a labelled estimate for
    /// requests it did not report on. They are kept apart on purpose: only the first
    /// may ever be called measured.
    tokens_measured: u64,
    tokens_estimated: u64,
    /// Charged for requests the endpoint never answered (W8-BUDGET ①). Kept apart
    /// from `tokens_estimated` so no reader can mistake a reservation for the cost of a
    /// request the provider served.
    tokens_reserved: u64,
    /// One row per request, in the order they were issued.
    request_usage: Vec<RequestUsageRecord>,
    events_written: u64,
    started: Instant,
    /// The turn's start as a timestamp, so a budget snapshot can state when its metering
    /// began instead of implying "before this turn".
    started_at: String,
    approval_wait_ms: u64,
    finalization_attempts: u64,
    /// Every dispatched operation, in dispatch order. The cancel resolution and its
    /// deterministic fact list are projections of this ledger (D4.5-A6).
    operations: OperationLedger,
    side_effect_unknown: bool,
    execution_quiescent: bool,
    last_answer: String,
    /// How many of this turn's requests were answered — a provider report came back,
    /// whatever it said.
    ///
    /// The wrap-up exists to turn something the model said (a tool request, a partial
    /// answer) into words the user can read. A turn whose every request ended without a
    /// report has said nothing: asking again would not summarize work, it would retry an
    /// endpoint the turn's own clock already stopped, and a slow provider would hold the
    /// turn open past the budget that fired (A12).
    answered_requests: u64,
    /// The output ceiling the most recent request actually carried, so a record
    /// written afterwards states the same number the endpoint was given.
    last_request_max_tokens: u64,
    /// The id of the verifier run this turn is on. Attempt 1 keeps
    /// `verification:<turn>`; later attempts carry their ordinal.
    verification_id: String,
    /// How many times the verifier has run. The evidence ids derive from the
    /// attempt-scoped id, so two runs can never be mistaken for one.
    verification_attempts: u64,
    /// How many follow-ups the verifier's findings have driven so far.
    verification_follow_ups: u32,
    /// How many times this turn has already retried an empty completion.
    ///
    /// One is the whole allowance (D4.5-A5): a completed response with no text, no
    /// reasoning and no tool call is the provider never pronouncing on the request, and
    /// asking once more is a decision about *this* turn's state. A second retry would be
    /// a retry policy, which is what the budget and the request ceiling exist to bound.
    empty_completions: u32,
    /// How many times this turn has already answered an unreadable tool call with a note.
    ///
    /// One is the whole allowance (D4.5-PROTOCOL-RETRY). The failure is the model's own
    /// output being unusable — a long `exec.run` argument string whose JSON was corrupted
    /// in transit — so a byte-identical re-send is exactly what is *not* done: the retry
    /// carries one bounded note naming the problem and a remedy that exists here. The gate
    /// that decides whether even that is allowed is
    /// [`TurnSession::malformed_call_retry_allowed`], and a second unreadable answer ends
    /// the turn with the parser's own words on the record.
    malformed_call_retries: u32,
    /// How many times this turn has already re-asked after a pre-content silence.
    ///
    /// One is the whole allowance, for the same reason the empty-completion retry is
    /// one: a stream that never produced a byte is the endpoint never pronouncing on
    /// the request, so asking once more replays nothing — and a second retry is a
    /// retry policy, which the request ceiling exists to bound. A mid-stream silence
    /// never reaches this counter: what the user already read is not re-asked for.
    stream_idle_retries: u32,
    /// Whether this turn has already spent its one wrap-up request.
    ///
    /// A turn can reach its budget with nothing the user can read: every request went
    /// on tool calls and the answer never came. Asking for it once — with the tools
    /// withheld, inside a bounded deadline — is the difference between a delivery and
    /// a `completed` with an empty body. Once, not in a loop: a second request is how
    /// a budget turns into a retry policy.
    wrap_up_attempted: bool,
    /// The verdict the most recent verifier run returned, if it returned one.
    last_verdict: Option<Verdict>,
    /// Why no follow-up may be issued, when the turn's own facts forbid one.
    ///
    /// Set when a human refused an approval the model asked for: handing the
    /// verifier's findings back would ask the model to continue around an answer the
    /// turn already has, and the durable record would then show a refusal followed by
    /// work that assumed it away.
    follow_up_blocked: Option<String>,
    finalization_refs: Vec<pet_kernel::BlobRef>,
    /// Delivery prepared for the same append batch as its terminal.
    pending_delivery: Option<DeliveryPayload>,
    pending_cancel_resolution: Option<serde_json::Value>,
    /// How many `verification_evidence` records this turn wrote.
    ///
    /// The absence of evidence is one of the three facts that admit `delivered_unverified`,
    /// and an absence can only be asserted by the only code that could have written one.
    verification_evidence_records: u64,
    /// What the registered tools reported when asked about the end of this turn: whether
    /// they are all quiet, and what each still owes.
    ///
    /// Asked once and remembered. A tool that refused to go quiet would otherwise be asked
    /// a second time and could report quiet on the retry, which is the opposite of the fact
    /// the terminal is supposed to carry.
    turn_end_facts: Option<(bool, Vec<String>)>,
    /// A pilot cutoff abandoned a provider future without its stop acknowledgement.
    provider_stop_unconfirmed: bool,
    /// The context assembly this turn built last, passed back as the next one's
    /// `prior`.
    ///
    /// Held for the whole turn — every round and every verification follow-up — so a
    /// rebuild is an *append* on the cut this turn already made instead of a fresh
    /// decision from whatever the window still holds. `None` only before the first
    /// assembly of the turn, and even then the durable `context_compaction` record is
    /// what the assembly starts from.
    context: Option<pet_context::ContextState>,
    /// Whether the assembly in `context` was really handed to a provider.
    ///
    /// The prefix guard may only compare against a request the endpoint saw, and the assembler
    /// cannot tell a rebuild-after-a-refusal from a settled earlier round by looking at the
    /// state. This flag is that fact: `false` from the moment an assembly is built until
    /// `note_dispatch` confirms the wire took it.
    context_was_requested: bool,
    /// Where `baseline` came from (CACHE Task 2).
    ///
    /// `baseline` is the last request of the **conversation before this turn**; this says whether
    /// this process remembered it or read it back from the log after a restart. The origin that
    /// reaches a record is the one the assembly decided per request — a turn's first request can
    /// compare against this baseline while its later ones compare against the round just before
    /// them, so one turn-level answer would be wrong for one of the two.
    baseline_kind: pet_kernel::event::BaselineSource,
    /// The last request this **conversation** made before this turn, as the guard needs it.
    ///
    /// Read once, at construction, from the process's context memory. `None` when the process has
    /// not seen this conversation (a restart, an evicted entry, a bare runner): the turn's first
    /// request then makes no claim rather than a claim against something it cannot see.
    baseline: Option<pet_context::PrefixBaseline>,
    /// Whether this turn has assembled a context yet.
    ///
    /// `context.is_none()` used to answer this, and it still *looks* like it does — but the
    /// first assembly of a turn now inherits the previous turn's state (so the prefix guard has
    /// a baseline), which would make that test false from the first round of every turn but the
    /// first. The decision it gates (D6's catalog degradation) is "on this turn's first
    /// assembly", so it is asked as exactly that.
    first_assembly: bool,
    /// The files this turn's own successful writes left behind, last write per path, with
    /// the digest read back immediately after each write.
    ///
    /// Turn-scoped on purpose. A process-global ledger would let one turn's files answer
    /// for another's — a later turn that wrote nothing would verify against whatever the
    /// earlier one left, and `mode: "artifacts"` would then be a claim about the process
    /// rather than about this turn. Only the writes the harness itself observed are here;
    /// a path the model mentions but no tool wrote never enters this list.
    artifacts: Vec<ArtifactEntry>,
    /// The image attachments this turn loaded from the workspace, resolved once at the
    /// start of the turn (D4.5-A9). A file that changed, vanished or is not an image is in
    /// here as a refusal with its reason, not as a silently dropped attachment.
    images: Vec<LoadedImage>,
    /// Every media fact a **tool** produced by reading a file during this turn (B12/F14).
    ///
    /// Kept apart from `images` because the two facts are different: `images` came with the
    /// submission and belong to the message that asked, while these were produced mid-turn
    /// and may only travel in a request that comes *after* the call that read them. That is
    /// what stops an image the submission already carried from standing in for one a tool
    /// read. The delivery decision is not taken here — the model's declared capability is —
    /// so what the model is told is derived from the same list at request time.
    read_media: Vec<ToolMediaFact>,
    /// How many bounded overflow recoveries this turn has spent.
    ///
    /// Two, ever: the first narrows the window to three quarters, the second to a half, and
    /// after that the turn stops asking instead of compacting forever.
    overflow_recoveries: u32,
    /// The window factor the next assembly uses, when an overflow narrowed it. `0` means
    /// "the declared window", which is the state of every turn that never overflowed.
    overflow_shrink_percent: u64,
    /// True for exactly the assembly that answers a context-length rejection: it asks the
    /// assembler for one more cut than the estimate would, because the endpoint's refusal is
    /// better evidence than our own bytes-per-token guess (D4.5-A9).
    force_fold_next: bool,
    /// Calls the model asked for that this harness refused **before** an operation existed.
    ///
    /// H0-A07/B03: an unknown tool name and a failed `prepare` write a self-paired
    /// `unpaired_synthetic` `tool_result` and nothing else. The contract is right that such
    /// a call must not be given an `effectClass` or a ledger entry — nothing started, so
    /// there is nothing to resolve or attest (C5/C10) — but the *model* then never saw its
    /// own refusal: the context builder replays a `tool_result` only when this round's
    /// calls contain its id, and there is no `tool_call` to pair with. The correction loop
    /// the whole design rests on was broken at exactly the point where the model was
    /// wrong.
    ///
    /// So the rejected call keeps its identity here — id, name, the arguments it sent and
    /// the reason it was refused — and [`TurnSession::request_messages`] replays it as an
    /// assistant `tool_calls` message followed by the refusal as the answer. The store's
    /// record is untouched: still one synthetic result, still no operation, still no
    /// invented effect class. The two carriers say different things on purpose — the store
    /// says "nothing ran", the wire says "you asked for this and here is why it did not".
    rejected_calls: Vec<RejectedCall>,
    rejection_replay: RejectionReplay,
    /// What the assistant already remembered about this user and their work, snapshotted
    /// before the turn's first request.
    ///
    /// A snapshot, not a live read: "the model was shown this" has to be answerable after the
    /// turn, and re-reading memory per request would let a fact that arrived mid-turn be
    /// claimed as something the model had all along. `None` means this deployment serves no
    /// memory at all.
    memory: Option<MemoryInjection>,
    /// Questions already answered in this turn, keyed by what the question *is* (its text and
    /// its choices), not by call id.
    ///
    /// This is what keeps a model that asks the same thing twice from popping a second card:
    /// the person answered once, and both calls get that answer.
    asked_questions: std::collections::BTreeMap<String, QuestionAnswer>,
    /// Wall-clock spent waiting for a person to answer a question. Excluded from the turn's
    /// budget for the same reason approval wait is: a person thinking is not the turn running.
    question_wait_ms: u64,
    /// Which declaration set this turn's requests carry, and what the degradation saved
    /// (D6). `Full` until an assembly measures that the full set leaves no room for an
    /// answer; degraded at most once per turn, for the reason stated on [`ToolCatalog`].
    tool_catalog: ToolCatalog,
    /// The **first** failure this turn observed, for the terminal's reason-code order
    /// (P1-11). See [`readout::FailureLedger`]: recording happens where the failure was
    /// observed, not where the turn was closed, or "first" would mean "first one the closing
    /// branch happened to build".
    failures: readout::FailureLedger,
}

/// The identity a request is made as, for the **tool table it really attaches**.
///
/// The table is not a property of the turn, it is a property of one request: a round carries the
/// declarations, the finalization that asks for the missing answer withholds them (`offer_tools`
/// is `false` there), and a summary carries none either. A request with no `tools` array is a
/// different cache domain from the same words with one, so the identity — and therefore the epoch
/// booked in the usage row — is built here, from the table that really goes out.
pub(super) fn context_identity_with_tools(
    base: &pet_context::ContextIdentity,
    declarations: &[ToolDeclaration],
) -> pet_context::ContextIdentity {
    pet_context::ContextIdentity {
        // One read of one list: the digest and the names must describe the same `tools` array,
        // or the projection would state a table the request does not carry.
        tool_schema_digest: tool_schema_digest(declarations),
        tool_names: declarations
            .iter()
            .map(|declaration| declaration.name.clone())
            .collect(),
        ..base.clone()
    }
}

/// A digest of the tool declarations **a request attaches**, in the order they are attached:
/// name, description and parameter schema, canonically serialized.
///
/// Taken from `TurnSession::request_declarations` rather than from the registry, so a degraded
/// catalog and a full one are two different digests — they are two different `tools` arrays on
/// the wire, and the degraded one is the turn's final word on what the model can call. A digest
/// that could not be computed is stated as such instead of being left empty: two failures must
/// not look like one configuration.
pub(super) fn tool_schema_digest(declarations: &[ToolDeclaration]) -> String {
    serde_json::to_value(declarations)
        .ok()
        .and_then(|value| pet_kernel::canonical::payload_digest(&value).ok())
        .unwrap_or_else(|| "tool-schema:unavailable".to_string())
}
