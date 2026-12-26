//! Runtime hook points: a controlled subset of the extension surface the kernel plan
//! names, with the failure isolation that unattended runs need.
//!
//! Six loop-side points ([`LOOP_POINTS`]) and six tool-side ones ([`TOOL_POINTS`]). The tool
//! points are the places one call already had a decision at, plus the two that report what
//! the call produced.
//!
//! The tool points sit where the pipeline already decides something, in the order one call
//! meets them:
//!
//! * [`HookPoint::Validating`] — before the tool validates the arguments. The only tool
//!   point whose `calls` rewrite can move arguments, because nothing has read them yet.
//! * [`HookPoint::Permitting`] — at the permission decision, before the call's intent, its
//!   `toolCall` and the decision are written. A rewrite may still move arguments; the
//!   rewritten call is validated again, and it is the call the record and the decision
//!   describe.
//! * [`HookPoint::Starting`] — at the execute barrier, after every decision and immediately
//!   before the side effect. Arguments are frozen here (the durable record, the permission
//!   decision and the authorization digest already name them), so a `calls` rewrite is a
//!   typed fault rather than a silent no-op; the point can still speak a directive or block.
//! * [`HookPoint::BeforeExecute`] — the last extension point, after the `Starting` gate and
//!   after the person a call asked (when it asked one), with `Tool::execute` not yet called.
//!   Arguments are frozen for the same reason; a directive or a block still apply.
//! * [`HookPoint::AfterExecute`] — the call's result is on the record. The execution was
//!   produced when `Tool::execute` returned; its result record, the operation projection and
//!   the commit landed before this point is delivered, so the hook is told about a value that
//!   already exists rather than consulted about a pending write. The value is handed over
//!   read-only and whole ([`AfterExecuteView`]) — `output` and `details` are readable; a
//!   rewrite may state a directive, and a block stops the work that would follow. A reply
//!   whose calls ran together is reported only after every one of them finished and was
//!   written down.
//! * [`HookPoint::Observe`] — the result record and its operation projection are committed.
//!   The hook reads the same [`ToolResultPayload`] the record carries ([`ObserveView`]); a
//!   rewrite may state a directive, and a block stops the work that would follow.
//!
//! The two result points carry their facts in a read-only view rather than in
//! [`HookPayload`]: the payload is the writable patch surface, and what an execution did (or
//! what was committed) is not a patch a hook gets to make. Their payload therefore starts
//! empty at every handler, and a rewrite that states `calls` or `text` there is a typed
//! fault.
//!
//! Three properties this module is built around:
//!
//! 1. **No hook, no change.** A session with nothing registered costs one map lookup and
//!    returns the payload untouched. The loop's own sequence is what it always was;
//!    `runner::turn` pins that with a baseline test.
//! 2. **A fault is one hook's fault.** A handler that errors, times out, panics (while
//!    building its future or while it runs) or returns a rewrite that would move a call's
//!    identity or state text at a point that does not read it produces a [`HookFailure`] and
//!    nothing else. What happens next is the
//!    *policy's* decision: [`OnFailure::Pause`] pauses that hook and lets the loop
//!    continue, [`OnFailure::Block`] fails the point closed. No fault reaches the turn as
//!    an error, a tool, or another hook.
//! 3. **A block is a policy statement, not a crash.** The loop ends the turn at the point
//!    that was blocked, so the record says a hook refused rather than that something broke.
//!    The terminal is `tool_policy_denied`, except at `StepStarting`, where the budget is
//!    asked first: a spent step ceiling is the budget's own terminal.
//!
//! Cancellation beats every hook: each attempt is raced against the turn's [`CancelToken`]
//! with the cancel branch first, and the token is read **again** after the attempt resolves
//! but before any verdict, failure or pause is consumed — a hook may cancel the turn inside
//! the same poll that answers, and that answer must not survive the stop it caused.

use std::collections::BTreeMap;
use std::future::Future;
use std::panic::AssertUnwindSafe;
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::task::{Context, Poll};

use pet_kernel::event::{OperationState, ToolResultPayload};
use pet_kernel::ports::{ToolCallDraft, ToolExecution};
use pet_kernel::CancelToken;
use serde_json::{json, Value};
use tokio::time::{sleep_until, timeout, Duration, Instant};

/// Where in the loop a hook may act.
///
/// Each point is one place the loop already had a decision; the names are the plan's, so a
/// later tool-side extension does not rename the loop's half.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash)]
pub enum HookPoint {
    /// The turn is beginning, before any model request: a host may state a directive for it
    /// or refuse it outright.
    TurnStarting,
    /// A message the model produced is about to be appended to the conversation.
    MessageAppending,
    /// One model round is beginning.
    StepStarting,
    /// The reply's tool calls are about to be dispatched, as one batch.
    ToolBatchStarting,
    /// The step's model output has been read and the step is about to stop.
    StepStopping,
    /// A tool step is finished and the loop is about to start another one.
    StepContinuing,

    // -- tool-side points -------------------------------------------------
    /// A tool call's arguments are about to be validated. Nothing has read them yet, so a
    /// `calls` rewrite here can still change what runs; [`HookPoint::Permitting`] is the
    /// other point before the call is written down.
    Validating,
    /// A tool call is about to be judged by the permission layer. It runs before the call's
    /// intent, `toolCall` and permission decision are written, so a rewrite here is still
    /// recordable: the rewritten arguments are validated again and become the call the
    /// record and the decision describe.
    Permitting,
    /// A tool call is past every decision and its side effect is about to begin. Arguments
    /// are frozen — the durable `toolCall`, the permission decision and the authorization
    /// digest already name them — so a `calls` rewrite is a typed fault. A directive or a
    /// block still apply. [`HookPoint::BeforeExecute`] runs between this gate and the
    /// `Tool::execute` call.
    Starting,
    /// A tool call is about to run: every check, the `Starting` gate and the person's answer
    /// (when the call asked one) are behind it, and `Tool::execute` has not been called. The
    /// last extension point. Arguments are frozen for the same reason as at `Starting` — they
    /// were authorized on these bytes — so a `calls` rewrite is a typed fault; a directive or
    /// a block still apply.
    BeforeExecute,
    /// The call's result is written down: `Tool::execute` returned earlier, and its result
    /// record, the operation projection and the commit that record belongs to have landed. The
    /// point reports that earlier value, not a pending write. The execution is handed over
    /// read-only and whole ([`AfterExecuteView`]), `output` and `details` included; the
    /// writable payload starts empty, so a rewrite may state a directive only. A block stops
    /// the work that would follow — it does not undo the execution that already happened, nor
    /// withdraw the record already written.
    ///
    /// A reply whose calls ran as one concurrent group is reported once every call of the
    /// group finished and was written down.
    AfterExecute,
    /// The result record and its operation projection are committed. The hook reads the same
    /// [`ToolResultPayload`] the record carries, with the projected [`OperationState`]
    /// ([`ObserveView`]); as at `AfterExecute`, a rewrite may state a directive only, and a
    /// block stops the work that would follow.
    Observe,
}

impl HookPoint {
    pub fn as_str(self) -> &'static str {
        match self {
            HookPoint::TurnStarting => "turn_starting",
            HookPoint::MessageAppending => "message_appending",
            HookPoint::StepStarting => "step_starting",
            HookPoint::ToolBatchStarting => "tool_batch_starting",
            HookPoint::StepStopping => "step_stopping",
            HookPoint::StepContinuing => "step_continuing",
            HookPoint::Validating => "validating",
            HookPoint::Permitting => "permitting",
            HookPoint::Starting => "starting",
            HookPoint::BeforeExecute => "before_execute",
            HookPoint::AfterExecute => "after_execute",
            HookPoint::Observe => "observe",
        }
    }

    /// Whether a rewrite at this point may still move a call's arguments.
    ///
    /// True everywhere the call has not yet been written down: the loop points, `Validating`
    /// (nothing read the arguments yet) and `Permitting` (the call's intent, `toolCall` and
    /// permission decision are written after this point, so a rewrite is re-validated and
    /// recorded). False at `Starting` and `BeforeExecute`, where every one of those records
    /// already names the arguments the side effect would run with, and at the result points,
    /// which are about a call that already ran.
    fn arguments_may_move(self) -> bool {
        !matches!(
            self,
            HookPoint::Starting
                | HookPoint::BeforeExecute
                | HookPoint::AfterExecute
                | HookPoint::Observe
        )
    }

    /// Whether this point reports a result rather than a decision.
    ///
    /// A result point is served by [`HookRegistry::run_result`], which hands the hook a
    /// read-only [`HookResultView`]; its payload carries no calls and no text at all.
    fn is_result_point(self) -> bool {
        matches!(self, HookPoint::AfterExecute | HookPoint::Observe)
    }

    /// Whether the loop reads [`HookPayload::text`] at this point.
    ///
    /// `MessageAppending` reads it as the model's message and `StepStopping` as the answer the
    /// step closes with. Every other point has no consumer — the result points have no text
    /// at all — so a rewrite stating text there would be dropped on the floor; such a rewrite
    /// is refused whole instead.
    fn carries_text(self) -> bool {
        matches!(self, HookPoint::MessageAppending | HookPoint::StepStopping)
    }
}

/// Every loop-side point, in loop order. A hook that does not narrow [`LoopHook::points`]
/// runs at all of them.
pub const LOOP_POINTS: &[HookPoint] = &[
    HookPoint::TurnStarting,
    HookPoint::MessageAppending,
    HookPoint::StepStarting,
    HookPoint::ToolBatchStarting,
    HookPoint::StepStopping,
    HookPoint::StepContinuing,
];

/// Every tool-side point, in the order one call meets them.
///
/// Deliberately not part of the default [`LoopHook::points`]: a hook that states no points
/// keeps running where it always did, and seeing every tool call of every session is
/// something a host has to ask for.
pub const TOOL_POINTS: &[HookPoint] = &[
    HookPoint::Validating,
    HookPoint::Permitting,
    HookPoint::Starting,
    HookPoint::BeforeExecute,
    HookPoint::AfterExecute,
    HookPoint::Observe,
];

/// What the runtime does when **this** hook faults (error, timeout, panic, illegal rewrite).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum OnFailure {
    /// Pause this hook for the rest of its registration and carry on. The turn, the other
    /// hooks and the pending tool work are unaffected.
    Pause,
    /// Fail the point closed: the loop ends the turn the way a block would, naming the hook.
    Block,
}

impl OnFailure {
    pub fn as_str(self) -> &'static str {
        match self {
            OnFailure::Pause => "pause",
            OnFailure::Block => "block",
        }
    }
}

/// One hook's declared policy.
///
/// `timeout_ms: None` means no timer of the hook's own: the turn's wall clock and cancel
/// token are the bounds, which is why no new numeric ceiling is introduced here. A host that
/// wants a tighter bound states one.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct HookPolicy {
    pub on_failure: OnFailure,
    pub timeout_ms: Option<u64>,
    /// Lower runs first. Ties keep registration order.
    pub order: i64,
    /// A disabled hook stays registered and never runs; unlike a pause, nothing sets this
    /// at runtime.
    pub enabled: bool,
}

impl Default for HookPolicy {
    fn default() -> Self {
        HookPolicy {
            on_failure: OnFailure::Pause,
            timeout_ms: None,
            order: 0,
            enabled: true,
        }
    }
}

/// What one hook said about a point.
///
/// Only the fields a rewrite states are replaced; everything else keeps travelling down the
/// chain, so two hooks can rewrite different parameters of the same point and the later one
/// wins where they overlap.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct HookPayload {
    /// A line handed to the next model request, in the trailing position the environment
    /// line and the malformed-call note already use. One request only: the loop takes it.
    pub directive: Option<String>,
    /// The text this point is about: the model's message (`MessageAppending`) or the
    /// answer the step is stopping with (`StepStopping`). Those are the only points that read
    /// it; a rewrite that states it anywhere else is an [`HookFault::InvalidRewrite`]. The
    /// result points start with no text and refuse one whole.
    pub text: Option<String>,
    /// The calls a `ToolBatchStarting` point is about. A rewrite may change arguments;
    /// identity (`call_index`, `tool_name`, order and count) must survive — see
    /// [`rewrite_is_legal`]. The result points start with no calls and refuse one whole:
    /// the call they are about is the read-only [`HookResultView`]'s.
    pub calls: Option<Vec<ToolCallDraft>>,
}

impl HookPayload {
    /// Replaces every field `rewrite` states, and only those.
    fn merge(&mut self, rewrite: HookPayload) {
        if rewrite.directive.is_some() {
            self.directive = rewrite.directive;
        }
        if rewrite.text.is_some() {
            self.text = rewrite.text;
        }
        if rewrite.calls.is_some() {
            self.calls = rewrite.calls;
        }
    }
}

/// What a hook decides.
#[derive(Clone, Debug, PartialEq)]
pub enum HookDecision {
    /// Nothing to say; the point proceeds as the loop planned it.
    Allow,
    /// Nothing to change, but the hook did look (the "observe" shape). Distinct from
    /// `Allow` so a host can tell an observing hook from a silent one at the point.
    Observe,
    /// Refuse the point. The loop ends the turn at this point, naming the hook.
    Block { reason: String },
    /// State the parameters this hook changes. Only the fields set here are replaced.
    Rewrite(HookPayload),
}

/// What a handler may fail with.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct HookError {
    pub message: String,
}

impl HookError {
    pub fn new(message: impl Into<String>) -> HookError {
        HookError {
            message: message.into(),
        }
    }
}

/// What went wrong with one hook, as a typed fact rather than a string the reader has to
/// parse back into a kind.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum HookFault {
    Error(String),
    Timeout,
    Panic,
    /// A `Rewrite` the point cannot honour: it would have changed a call's identity (count,
    /// order, `call_index` or `tool_name`), stated text at a point that does not read text,
    /// or stated calls or text at a result point, which reports both read-only. The whole
    /// rewrite is refused, so none of its other fields take effect either.
    InvalidRewrite(String),
}

impl HookFault {
    pub fn as_str(&self) -> &'static str {
        match self {
            HookFault::Error(_) => "error",
            HookFault::Timeout => "timeout",
            HookFault::Panic => "panic",
            HookFault::InvalidRewrite(_) => "invalid_rewrite",
        }
    }

    pub fn message(&self) -> Option<&str> {
        match self {
            HookFault::Error(message) | HookFault::InvalidRewrite(message) => Some(message),
            HookFault::Timeout | HookFault::Panic => None,
        }
    }
}

/// One `hook.failed` fact: which hook, at which point, under which policy, and what the
/// fault was. The loop writes it to the audit log — the same place the event vocabulary's
/// closed set already sends operational facts it cannot express as events
/// (`TurnSession::record_memory_injection`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct HookFailure {
    pub hook_id: String,
    pub point: HookPoint,
    pub on_failure: OnFailure,
    pub fault: HookFault,
    /// What the policy did about it.
    pub paused: bool,
}

impl HookFailure {
    fn new(
        hook_id: &str,
        point: HookPoint,
        on_failure: OnFailure,
        fault: HookFault,
    ) -> HookFailure {
        HookFailure {
            hook_id: hook_id.to_string(),
            point,
            on_failure,
            fault,
            paused: false,
        }
    }

    pub fn audit_detail(&self, session_id: &str, turn_id: &str) -> Value {
        let mut detail = json!({
            "hookId": self.hook_id,
            "point": self.point.as_str(),
            "onFailure": self.on_failure.as_str(),
            "fault": self.fault.as_str(),
            "paused": self.paused,
            "sessionId": session_id,
            "turnId": turn_id,
        });
        if let Some(message) = self.fault.message() {
            // The same ceiling every `reasonCodes[].detail` is held to, stated once in
            // `lib.rs` rather than copied here.
            detail["message"] = json!(message
                .chars()
                .take(crate::REASON_DETAIL_LIMIT)
                .collect::<String>());
        }
        detail
    }
}

/// How a point ended.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum HookVerdict {
    /// Run the loop's own decision with the final payload.
    Continue,
    /// One hook refused the point; nothing after it ran.
    Blocked { hook_id: String, reason: String },
    /// The turn was cancelled while a hook was running. Cancellation wins over the hook's
    /// own outcome and over its timeout.
    Cancelled,
    /// The turn's wall clock ran out while a hook was running. This is the budget's fact, not
    /// a hook fault: the chain stopped where it was, nothing was paused, and the caller ends
    /// the turn with the budget terminal.
    OutOfTime,
}

/// What a chain said about one point, as the call site has to act on it.
///
/// The loop's call sites and the tool call pipeline both read a point this way, so the three
/// outcomes are named once rather than re-derived from [`HookVerdict`] at each site.
pub(crate) enum HookStop {
    /// Run the call site's own decision with the payload the chain ended with.
    Continue(HookPayload),
    /// One hook refused the point; the turn ends the way a policy denial does.
    Blocked { hook_id: String, reason: String },
    /// The turn was cancelled while a hook ran; cancellation outranks the hook's outcome.
    Cancelled,
    /// The turn's wall clock ran out while a hook ran; the caller ends it as a budget stop.
    OutOfTime,
}

/// The facts a hook may read. Everything here is a fact the loop already holds; nothing is
/// derived for the hook's benefit alone.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct HookContext {
    pub session_id: String,
    pub turn_id: String,
    pub point: HookPoint,
    /// Model rounds begun in this turn (1-based at `StepStarting`).
    pub step: u64,
    /// Model requests made so far this turn.
    pub model_calls: u64,
    /// The turn's declared request ceiling, when it has one.
    pub request_limit: Option<u64>,
    /// Verification follow-ups issued so far this turn.
    pub verification_follow_ups: u32,
    /// The ceiling those follow-ups are held to.
    pub verification_follow_up_limit: u32,
    /// Whether the submission declared a verification at all.
    pub verification_declared: bool,
}

/// What a result point is about, read-only.
///
/// The facts are the kernel values the call already produced, borrowed rather than copied or
/// re-derived: an [`AfterExecute`](HookResultView::AfterExecute) hook reads the
/// [`ToolExecution`] the tool returned, an [`Observe`](HookResultView::Observe) hook reads
/// the same [`ToolResultPayload`] the committed record carries. The writable
/// [`HookPayload`] stays separate, so no rewrite at a result point can change what happened.
#[derive(Clone, Copy, Debug)]
pub enum HookResultView<'a> {
    /// [`HookPoint::AfterExecute`]: the execution `Tool::execute` returned, delivered after
    /// that value became a result record.
    AfterExecute(AfterExecuteView<'a>),
    /// [`HookPoint::Observe`]: the committed result record and the operation state the same
    /// commit projected.
    Observe(ObserveView<'a>),
}

impl HookResultView<'_> {
    /// The point this view answers. A call site passes the matching [`HookContext`].
    pub fn point(self) -> HookPoint {
        match self {
            HookResultView::AfterExecute(_) => HookPoint::AfterExecute,
            HookResultView::Observe(_) => HookPoint::Observe,
        }
    }
}

/// What one call's execution did, as [`HookPoint::AfterExecute`] sees it.
///
/// The tool's own return, borrowed whole rather than summarised or trimmed: [`ToolExecution`]
/// states the outcome, summary, output bytes, output digest, exit code, error class,
/// truncation, quiescence and whether the side effect had begun, and every one of those fields
/// is readable here — `output` (the bytes the tool captured) and `details` (the structured
/// facts it established) included. The view adds the operation id and the tool's name over the
/// same value. These are the values exactly as `Tool::execute` returned them: a commit-layer
/// rewrite such as the `plan.update` revision lands in the record's own copy of the blob, never
/// in this borrowed one, and the record's `outputDigest` names that stored copy rather than the
/// `output_digest` field here. Approvals, questions and rewind documents belong to the call
/// rather than to its execution and are not reachable from this view.
#[derive(Clone, Copy, Debug)]
pub struct AfterExecuteView<'a> {
    pub operation_id: &'a str,
    pub tool_name: &'a str,
    /// The tool's return, whole: `output` and `details` are part of it.
    pub execution: &'a ToolExecution,
}

/// What one call's committed result says, as [`HookPoint::Observe`] sees it.
#[derive(Clone, Copy, Debug)]
pub struct ObserveView<'a> {
    /// The typed payload the result record carries, not a second decoding of it.
    pub result: &'a ToolResultPayload,
    /// The state the same commit projected onto the operation row. `Observed` is a middle
    /// state: the row may go on to `Committed`, `Unknown` or be reconciled afterwards.
    pub state: OperationState,
}

/// The result of running one point's chain.
#[derive(Clone, Debug)]
pub struct HookRun {
    pub verdict: HookVerdict,
    pub payload: HookPayload,
    pub failures: Vec<HookFailure>,
}

impl HookRun {
    fn empty(payload: HookPayload) -> HookRun {
        HookRun {
            verdict: HookVerdict::Continue,
            payload,
            failures: Vec::new(),
        }
    }
}

pub type HookFuture<'a> =
    Pin<Box<dyn Future<Output = Result<HookDecision, HookError>> + Send + 'a>>;

/// One registered handler.
pub trait LoopHook: Send + Sync {
    /// Stable name, unique within a session. It is what a policy, an audit row and a test
    /// refer to.
    fn id(&self) -> &str;

    fn policy(&self) -> HookPolicy {
        HookPolicy::default()
    }

    /// The points this hook runs at. Narrow it; the default is the six loop points.
    ///
    /// A tool point has to be named ([`TOOL_POINTS`]): a hook that states nothing must not
    /// start seeing every tool call of its session, which is what changing the default
    /// would have done to every hook already registered.
    fn points(&self) -> &'static [HookPoint] {
        LOOP_POINTS
    }

    fn handle<'a>(&'a self, context: &'a HookContext, payload: &'a HookPayload) -> HookFuture<'a>;

    /// Answers one result point (`AfterExecute`/`Observe`) with the result beside the
    /// payload.
    ///
    /// `payload` is the patch surface and starts empty at a result point; `view` is the
    /// result, read-only. The default forwards to [`LoopHook::handle`], so a hook written
    /// before result points existed keeps working unchanged: it runs with the empty payload
    /// and cannot see the result, which is exactly what it did when the point did not exist.
    fn handle_result<'a>(
        &'a self,
        context: &'a HookContext,
        payload: &'a HookPayload,
        _view: &'a HookResultView<'a>,
    ) -> HookFuture<'a> {
        self.handle(context, payload)
    }
}

/// Which registrations one dispatch group's result delivery may reach, frozen when that group
/// began.
///
/// The result points report after the group that produced the call has closed, not where the
/// call started, and a session may register or drop a hook in between. Asking the registry
/// again at delivery answers with whoever is there *then*: a handler registered during the
/// group would be told about a result it had no say in — and could block on it — while a group
/// that began with nobody registered would still find nobody to tell. The rule the loop wants
/// is the other one: a new registration starts with the next group. So the group answers the
/// question once, at its start, and hands that answer to
/// [`HookRegistry::run_result_scoped`].
///
/// The answer is an exclusive bound on the registration sequence number. `seq` is allocated
/// monotonically, under the same lock that publishes a registration
/// ([`HookRegistry::register`]), so "was registered when this group began" and "has a `seq`
/// below the bound" name one set: a hook registered afterwards gets a `seq` at or above the
/// bound, and re-registering an id that was dropped allocates a fresh one, so the replacement
/// is outside the group as well. Removal, enablement and pause are deliberately not frozen;
/// the chain is read again at delivery, so an unregister or a pause that lands mid-group takes
/// effect there.
#[derive(Clone, Debug)]
pub struct HookSubscriptionSnapshot {
    session_id: String,
    point: HookPoint,
    admitted_below: u64,
    subscribed: bool,
}

impl HookSubscriptionSnapshot {
    /// The point this snapshot was taken for.
    pub fn point(&self) -> HookPoint {
        self.point
    }

    /// The session this snapshot was taken for.
    pub fn session_id(&self) -> &str {
        &self.session_id
    }

    /// Whether the group had anyone to tell at this point when it began: an enabled, unpaused
    /// registration that names the point.
    ///
    /// This is the boolean a call site keeps in place of "ask the registry again at delivery".
    /// `false` lets the group drop the execution value or the committed payload where it always
    /// did; `true` says they are worth keeping for one delivery. It is conservative in one
    /// direction only: a registration paused before delivery leaves that payload unclaimed.
    pub fn wants_result(&self) -> bool {
        self.subscribed
    }

    /// Whether a registration with this `seq` existed when the group began.
    fn admits(&self, seq: u64) -> bool {
        seq < self.admitted_below
    }
}

struct Registered {
    hook: Arc<dyn LoopHook>,
    policy: HookPolicy,
    paused: Arc<AtomicBool>,
    seq: u64,
}

/// Whether a registration would run at this point as it stands: enabled, not paused, and
/// declaring the point. Read at delivery, never from a [`HookSubscriptionSnapshot`], so a pause
/// or an unregister that lands mid-group still takes effect.
fn entry_is_live(entry: &Registered, point: HookPoint) -> bool {
    entry.policy.enabled
        && !entry.paused.load(Ordering::SeqCst)
        && entry.hook.points().contains(&point)
}

impl Clone for Registered {
    fn clone(&self) -> Self {
        Registered {
            hook: Arc::clone(&self.hook),
            policy: self.policy.clone(),
            paused: Arc::clone(&self.paused),
            seq: self.seq,
        }
    }
}

/// The runtime registry: hooks live per session, so one session's extension cannot act on
/// another's turn.
#[derive(Default)]
pub struct HookRegistry {
    sessions: Mutex<BTreeMap<String, Vec<Registered>>>,
    seq: AtomicU64,
}

impl std::fmt::Debug for HookRegistry {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let sessions = self
            .sessions
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        formatter
            .debug_struct("HookRegistry")
            .field("sessions", &sessions.len())
            .finish()
    }
}

impl HookRegistry {
    pub fn new() -> HookRegistry {
        HookRegistry::default()
    }

    /// Registers one hook for one session. A duplicate id in that session is refused: an
    /// id names one handler, and silently replacing it would let a second registration
    /// change the meaning of the first.
    pub fn register(&self, session_id: &str, hook: Arc<dyn LoopHook>) -> Result<String, HookError> {
        let id = hook.id().to_string();
        if id.is_empty() {
            return Err(HookError::new("a hook needs a non-empty id"));
        }
        let mut sessions = self
            .sessions
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let entries = sessions.entry(session_id.to_string()).or_default();
        if entries.iter().any(|entry| entry.hook.id() == id) {
            return Err(HookError::new(format!(
                "hook {id} is already registered for this session"
            )));
        }
        let seq = self.seq.fetch_add(1, Ordering::SeqCst);
        entries.push(Registered {
            policy: hook.policy(),
            hook,
            paused: Arc::new(AtomicBool::new(false)),
            seq,
        });
        Ok(id)
    }

    /// Removes one hook from one session. `true` when it was there.
    pub fn unregister(&self, session_id: &str, hook_id: &str) -> bool {
        let mut sessions = self
            .sessions
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let Some(entries) = sessions.get_mut(session_id) else {
            return false;
        };
        let before = entries.len();
        entries.retain(|entry| entry.hook.id() != hook_id);
        let removed = entries.len() != before;
        if entries.is_empty() {
            sessions.remove(session_id);
        }
        removed
    }

    /// The ids registered for a session, in run order at every point they declare.
    pub fn registered(&self, session_id: &str) -> Vec<String> {
        let sessions = self
            .sessions
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let mut entries: Vec<Registered> = sessions.get(session_id).cloned().unwrap_or_default();
        entries.sort_by_key(|entry| (entry.policy.order, entry.seq));
        entries
            .into_iter()
            .map(|entry| entry.hook.id().to_string())
            .collect()
    }

    /// Whether a session has any enabled, unpaused hook at this point. The loop asks this
    /// first so an empty registry never enters the async machinery at all.
    pub fn is_empty_for(&self, session_id: &str, point: HookPoint) -> bool {
        self.filtered(session_id, point).is_empty()
    }

    /// The hooks that would run at one point of one session, in run order.
    ///
    /// The registration question a host (or a test) asks before it bothers to state a
    /// policy: an id here is a hook this point would enter, and a paused or disabled hook is
    /// not one. [`HookRegistry::registered`] answers the wider "which ids exist" question
    /// without narrowing by point.
    pub fn active_hooks(&self, session_id: &str, point: HookPoint) -> Vec<String> {
        self.filtered(session_id, point)
            .into_iter()
            .map(|entry| entry.hook.id().to_string())
            .collect()
    }

    /// Whether a hook is currently paused (a `Pause` policy fired it).
    pub fn is_paused(&self, session_id: &str, hook_id: &str) -> bool {
        let sessions = self
            .sessions
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        sessions
            .get(session_id)
            .and_then(|entries| entries.iter().find(|entry| entry.hook.id() == hook_id))
            .map(|entry| entry.paused.load(Ordering::SeqCst))
            .unwrap_or(false)
    }

    /// Freezes which registrations may reach one result point's delivery for the group that is
    /// about to begin.
    ///
    /// Ask once, at the group's start: [`HookSubscriptionSnapshot::wants_result`] answers
    /// whether keeping the execution value or the committed payload is worth anything, and
    /// [`HookRegistry::run_result_scoped`] delivers to exactly the registrations that existed
    /// then. A registration made after this call belongs to the next group, and an unregister
    /// or a pause after it takes effect at delivery.
    pub fn subscriptions(&self, session_id: &str, point: HookPoint) -> HookSubscriptionSnapshot {
        let sessions = self
            .sessions
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let subscribed = sessions
            .get(session_id)
            .is_some_and(|entries| entries.iter().any(|entry| entry_is_live(entry, point)));
        // Read under the same lock `register` publishes under: every registration that is in
        // `entries` already has its `seq`, and one that arrives now is handed a `seq` at or
        // above this bound, so the two orders cannot interleave into a half-visible group.
        let admitted_below = self.seq.load(Ordering::SeqCst);
        HookSubscriptionSnapshot {
            session_id: session_id.to_string(),
            point,
            admitted_below,
            subscribed,
        }
    }

    fn filtered(&self, session_id: &str, point: HookPoint) -> Vec<Registered> {
        self.chain(session_id, point, None)
    }

    /// The registrations one point would enter, in run order.
    ///
    /// `admitted` narrows the chain to the registrations that existed when a group began
    /// ([`HookSubscriptionSnapshot`]). Everything else — enabled, unpaused, declares the point,
    /// still in the session — is read from the registry here, so a pause or a removal that
    /// landed after the snapshot still keeps that hook out.
    fn chain(
        &self,
        session_id: &str,
        point: HookPoint,
        admitted: Option<&HookSubscriptionSnapshot>,
    ) -> Vec<Registered> {
        let sessions = self
            .sessions
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let Some(entries) = sessions.get(session_id) else {
            return Vec::new();
        };
        let mut chain: Vec<Registered> = entries
            .iter()
            .filter(|entry| admitted.is_none_or(|snapshot| snapshot.admits(entry.seq)))
            .filter(|entry| entry_is_live(entry, point))
            .cloned()
            .collect();
        chain.sort_by_key(|entry| (entry.policy.order, entry.seq));
        chain
    }

    /// Runs one point's chain for one session.
    ///
    /// Sequential on purpose: the loop's order is the loop's contract, and a hook that
    /// rewrites what the next hook reads cannot be run beside it.
    ///
    /// `remaining` is what is left of the turn's wall clock, when the turn declared one. It
    /// is turned into one absolute deadline for the whole chain, so the handlers share the
    /// budget rather than each receiving it afresh: a hook that would otherwise wait forever
    /// cannot outlive the budget the turn was given, and the moment that budget runs out is a
    /// *budget* fact ([`HookVerdict::OutOfTime`]) rather than a hook fault — nothing about
    /// the hook failed, the turn simply ran out of time while it was waiting.
    pub async fn run(
        &self,
        context: &HookContext,
        payload: HookPayload,
        cancel: &CancelToken,
        remaining: Option<Duration>,
    ) -> HookRun {
        debug_assert!(
            !context.point.is_result_point(),
            "{} reports a result; it is served by `run_result`",
            context.point.as_str()
        );
        self.run_chain(context, payload, cancel, remaining, None, false)
            .await
    }

    /// Runs one point's chain under the turn's remaining clock, allowing an immediate
    /// (non-waiting) answer when that clock is already spent.
    ///
    /// Unlike [`HookRegistry::run`], an already-spent clock does not skip the handlers: each
    /// is polled once without waiting, so a synchronous guard can still decide. A handler
    /// that would wait is cut off immediately as `OutOfTime` and the rest of the chain does
    /// not run. Used for the request-ceiling `StepStarting` decision, whose request priority
    /// precedes the wall-clock gate while waiting still stays bounded by the turn's clock.
    pub(crate) async fn run_with_immediate_decision(
        &self,
        context: &HookContext,
        payload: HookPayload,
        cancel: &CancelToken,
        remaining: Option<Duration>,
    ) -> HookRun {
        debug_assert!(
            !context.point.is_result_point(),
            "{} reports a result; it is served by `run_result`",
            context.point.as_str()
        );
        self.run_chain(context, payload, cancel, remaining, None, true)
            .await
    }

    /// Runs one result point's chain: `AfterExecute` or `Observe`.
    ///
    /// The result travels as a read-only [`HookResultView`] — a borrow of the kernel facts
    /// the call already holds — and the writable payload starts empty, so a rewrite may
    /// state a directive only. Any rewrite carrying `calls` or `text` is refused whole
    /// ([`HookFault::InvalidRewrite`]): what the execution did, and what was committed, are
    /// the view's facts. An explicit `Block` stops the work that would follow, the same stop
    /// an earlier point's block means; it does not undo the execution that already happened,
    /// nor withdraw the result already written.
    ///
    /// Everything else is the point chain's, because this is the same chain machinery: the
    /// same protected poll, the cancel-first race, the one shared deadline, and the same
    /// error/panic/timeout and `Pause`/`Block` policy.
    ///
    /// The chain is the one registered *now*: this entry asks for a fresh
    /// [`HookSubscriptionSnapshot`] and delivers against it, which is the behaviour of a caller
    /// with no group to belong to. A call site that knows where its group began keeps the
    /// snapshot it took there and calls [`HookRegistry::run_result_scoped`].
    ///
    /// A session with nothing registered answers [`HookVerdict::Continue`] with an empty
    /// payload, so a call site can ask [`HookRegistry::subscriptions`] first and never build
    /// the view at all.
    pub async fn run_result(
        &self,
        context: &HookContext,
        view: &HookResultView<'_>,
        cancel: &CancelToken,
        remaining: Option<Duration>,
    ) -> HookRun {
        let snapshot = self.subscriptions(&context.session_id, context.point);
        self.run_result_scoped(&snapshot, context, view, cancel, remaining)
            .await
    }

    /// Runs one result point's chain against the subscriptions frozen when its group began.
    ///
    /// Same chain, same view, same policies as [`HookRegistry::run_result`]; the difference is
    /// *who* it reaches. Only a registration the snapshot admits runs, so a handler registered
    /// after the group began is not told about that group's result and cannot block on it, and
    /// a handler removed since is simply gone. A chain the snapshot admits nobody into answers
    /// [`HookVerdict::Continue`] with an empty payload without entering a handler.
    ///
    /// `snapshot` answers one session at one point; a caller that hands over another pair is
    /// outside the contract (a debug build says so, and a release build still cannot reach a
    /// registration made after the snapshot).
    pub async fn run_result_scoped(
        &self,
        snapshot: &HookSubscriptionSnapshot,
        context: &HookContext,
        view: &HookResultView<'_>,
        cancel: &CancelToken,
        remaining: Option<Duration>,
    ) -> HookRun {
        debug_assert_eq!(
            context.point,
            view.point(),
            "a result point's context and its view must name the same point"
        );
        debug_assert!(
            snapshot.session_id() == context.session_id && snapshot.point() == context.point,
            "a subscription snapshot answers one session at one point"
        );
        self.run_chain(
            context,
            HookPayload::default(),
            cancel,
            remaining,
            Some((snapshot, view)),
            false,
        )
        .await
    }

    async fn run_chain(
        &self,
        context: &HookContext,
        payload: HookPayload,
        cancel: &CancelToken,
        remaining: Option<Duration>,
        result_scope: Option<(&HookSubscriptionSnapshot, &HookResultView<'_>)>,
        immediate_when_spent: bool,
    ) -> HookRun {
        let (admitted, view) = match result_scope {
            Some((snapshot, view)) => (Some(snapshot), Some(view)),
            None => (None, None),
        };
        let chain = self.chain(&context.session_id, context.point, admitted);
        let deadline = remaining.map(|left| Instant::now() + left);
        let mut run = HookRun::empty(payload);
        for entry in chain {
            if cancel.is_cancelled() {
                run.verdict = HookVerdict::Cancelled;
                return run;
            }
            // What is left is read from the chain's deadline, not from the budget the caller
            // handed in: a handler that spent 35 ms of a 50 ms clock leaves the next one 15 ms.
            // A spent clock normally never enters a handler at all; the immediate-decision
            // mode polls it once without waiting so a synchronous answer can still decide.
            let expired_before_hook = clock_spent(deadline);
            if expired_before_hook && !immediate_when_spent {
                run.verdict = HookVerdict::OutOfTime;
                return run;
            }
            let policy = entry.policy.clone();
            let outcome = if expired_before_hook {
                let caught = CatchUnwind {
                    inner: invoke(entry.hook.as_ref(), context, &run.payload, view),
                };
                tokio::pin!(caught);
                let waker = std::task::Waker::noop();
                let mut poll_context = std::task::Context::from_waker(waker);
                match std::future::Future::poll(caught.as_mut(), &mut poll_context) {
                    std::task::Poll::Ready(Ok(decision)) => Attempt::Decision(decision),
                    std::task::Poll::Ready(Err(())) => Attempt::Fault(HookFault::Panic),
                    std::task::Poll::Pending => Attempt::OutOfTime,
                }
            } else {
                let attempt = invoke(entry.hook.as_ref(), context, &run.payload, view);
                attempt_with_policy(attempt, policy.timeout_ms, deadline, cancel).await
            };
            // A stop that landed while this hook was being polled outranks the answer it
            // gave in that same poll. The race inside `attempt_with_policy` only closes the
            // window where the stop is *already visible* when a poll starts; a hook that
            // cancels the token itself and then returns `Allow`/`Block`/`Err`/a rewrite, or
            // panics, resolves the very poll that cancelled the turn. Consuming that answer
            // would execute a call, write a `hook.failed` row, or pause a hook for a turn
            // that has already stopped, and none of that can be taken back afterwards.
            if cancel.is_cancelled() {
                run.verdict = HookVerdict::Cancelled;
                return run;
            }
            // The same deadline decides whether the answer may be adopted: a handler that
            // answers in the poll that outlives the budget answered for a turn that has
            // already run out of time, and its verdict, rewrite or fault must not take effect.
            // An immediate answer polled at an already-spent deadline is the one exception.
            if !expired_before_hook && clock_spent(deadline) {
                run.verdict = HookVerdict::OutOfTime;
                return run;
            }
            match outcome {
                Attempt::Cancelled => {
                    run.verdict = HookVerdict::Cancelled;
                    return run;
                }
                Attempt::OutOfTime => {
                    // The turn's budget, not this hook's timer: no `hook.failed` row and no
                    // policy is applied, because the hook did not fail — the turn ran out of
                    // time while it waited.
                    run.verdict = HookVerdict::OutOfTime;
                    return run;
                }
                Attempt::Decision(Ok(decision)) => match decision {
                    HookDecision::Allow | HookDecision::Observe => {}
                    HookDecision::Block { reason } => {
                        run.verdict = HookVerdict::Blocked {
                            hook_id: entry.hook.id().to_string(),
                            reason,
                        };
                        return run;
                    }
                    HookDecision::Rewrite(rewrite) => {
                        match adopt_rewrite(context.point, view.is_some(), &run.payload, rewrite) {
                            Ok(candidate) => run.payload = candidate,
                            Err(message) => {
                                let failure = HookFailure::new(
                                    entry.hook.id(),
                                    context.point,
                                    policy.on_failure,
                                    HookFault::InvalidRewrite(message),
                                );
                                if !absorb_failure(
                                    &mut run,
                                    failure,
                                    &entry.paused,
                                    policy.on_failure,
                                ) {
                                    return run;
                                }
                            }
                        }
                    }
                },
                Attempt::Decision(Err(error)) => {
                    let failure = HookFailure::new(
                        entry.hook.id(),
                        context.point,
                        policy.on_failure,
                        HookFault::Error(error.message),
                    );
                    if !absorb_failure(&mut run, failure, &entry.paused, policy.on_failure) {
                        return run;
                    }
                }
                Attempt::Fault(fault) => {
                    let failure =
                        HookFailure::new(entry.hook.id(), context.point, policy.on_failure, fault);
                    if !absorb_failure(&mut run, failure, &entry.paused, policy.on_failure) {
                        return run;
                    }
                }
            }
        }
        run
    }
}

/// The payload one rewrite produces, or the reason the whole patch is refused.
///
/// One rule per kind of point, and every rule refuses the patch whole: a field that survived
/// on its own would let an illegal `calls`, `text` or argument change travel beside a legal
/// directive.
fn adopt_rewrite(
    point: HookPoint,
    result_point: bool,
    before: &HookPayload,
    rewrite: HookPayload,
) -> Result<HookPayload, String> {
    if result_point {
        // A result point reports a call that already ran or was already committed. Its
        // payload starts with no calls and no text, and stating either would be a change to
        // the very facts the read-only view exists to hand over.
        if rewrite.calls.is_some() {
            return Err(format!(
                "a rewrite stated calls at {}; a result point reports its call read-only",
                point.as_str()
            ));
        }
        if rewrite.text.is_some() {
            return Err(format!(
                "a rewrite stated text at {}; a result point reports no text",
                point.as_str()
            ));
        }
        let mut candidate = before.clone();
        candidate.merge(rewrite);
        return Ok(candidate);
    }
    // `text` is *stated*, not merely carried: `Some("")` counts too, because a point with no
    // consumer would drop the field however it is spelled.
    let states_text = rewrite.text.is_some();
    let mut candidate = before.clone();
    candidate.merge(rewrite);
    // One legality rule for every point: a rewrite may not change a call's identity, may move
    // arguments only where the call has not been written down, and may state text only where
    // the loop reads it. A patch that breaks any of these is refused whole, so its other
    // fields — directive and calls alike — do not take effect either.
    if states_text && !point.carries_text() {
        return Err(format!(
            "a rewrite stated text at {}; the point does not read text",
            point.as_str()
        ));
    }
    if !rewrite_is_legal(before, &candidate) {
        return Err("a rewrite changed a call's identity; only arguments may move".to_string());
    }
    if moves_frozen_arguments(before, &candidate, point) {
        return Err(format!(
            "a rewrite moved a call's arguments at {}; the arguments were already validated, \
             recorded and decided, so only a point before that may move them",
            point.as_str()
        ));
    }
    Ok(candidate)
}

/// Records a fault and applies its policy. Returns `false` when the point must stop (a
/// `Block` policy), `true` when the chain continues.
fn absorb_failure(
    run: &mut HookRun,
    mut failure: HookFailure,
    paused: &AtomicBool,
    policy: OnFailure,
) -> bool {
    match policy {
        OnFailure::Pause => {
            paused.store(true, Ordering::SeqCst);
            failure.paused = true;
            run.failures.push(failure);
            true
        }
        OnFailure::Block => {
            let reason = match &failure.fault {
                HookFault::Timeout => format!("hook {} timed out", failure.hook_id),
                HookFault::Panic => format!("hook {} panicked", failure.hook_id),
                HookFault::Error(message) => {
                    format!("hook {} failed: {message}", failure.hook_id)
                }
                HookFault::InvalidRewrite(message) => {
                    format!(
                        "hook {} returned an illegal rewrite: {message}",
                        failure.hook_id
                    )
                }
            };
            run.verdict = HookVerdict::Blocked {
                hook_id: failure.hook_id.clone(),
                reason,
            };
            run.failures.push(failure);
            false
        }
    }
}

/// Arguments are the only thing a loop-side rewrite may move: a hook that reorders, renames
/// or adds calls would make the record of what the model asked for disagree with what ran.
fn rewrite_is_legal(before: &HookPayload, after: &HookPayload) -> bool {
    match (&before.calls, &after.calls) {
        (None, None) => true,
        (Some(old), Some(new)) => {
            old.len() == new.len()
                && old.iter().zip(new.iter()).all(|(old, new)| {
                    old.call_index == new.call_index && old.tool_name == new.tool_name
                })
        }
        // A rewrite may not introduce or drop the batch a point is about. Only the directive
        // is freely settable; `text` is checked at the point (see `HookPoint::carries_text`),
        // and the arguments of calls both sides share are checked past the record.
        (None, Some(_)) | (Some(_), None) => false,
    }
}

/// Whether a rewrite moves arguments a point has already written down.
///
/// [`rewrite_is_legal`] has already refused a changed count or identity, so this only reads
/// the arguments of the calls both sides share. It is a second question, not a second rule:
/// the identity rule above is the same one every point uses, and this one says where its
/// answer is allowed to take effect.
fn moves_frozen_arguments(before: &HookPayload, after: &HookPayload, point: HookPoint) -> bool {
    if point.arguments_may_move() {
        return false;
    }
    match (&before.calls, &after.calls) {
        (Some(old), Some(new)) => old
            .iter()
            .zip(new.iter())
            .any(|(old, new)| old.arguments != new.arguments),
        _ => false,
    }
}

/// Whether the chain's wall clock has nothing left: no deadline means the turn declared no
/// clock, and a deadline at or before now means the budget is spent.
fn clock_spent(deadline: Option<Instant>) -> bool {
    deadline.is_some_and(|deadline| deadline <= Instant::now())
}

enum Attempt {
    Cancelled,
    /// The turn's wall clock ran out: the budget's fact, not the hook's.
    OutOfTime,
    Decision(Result<HookDecision, HookError>),
    Fault(HookFault),
}

/// Defers `LoopHook::handle` (or `handle_result` when the point carries a view) into the
/// first poll of the returned future.
///
/// `handle` is a synchronous method that builds the handler's future, so calling it from
/// [`HookRegistry::run`] would run it outside [`CatchUnwind`] and let a panic there unwind
/// the whole turn. Polling it from inside this future puts the call under the same
/// boundary as the handler's own polls: both become [`HookFault::Panic`].
async fn invoke(
    hook: &dyn LoopHook,
    context: &HookContext,
    payload: &HookPayload,
    view: Option<&HookResultView<'_>>,
) -> Result<HookDecision, HookError> {
    match view {
        Some(view) => hook.handle_result(context, payload, view).await,
        None => hook.handle(context, payload).await,
    }
}

async fn attempt_with_policy<F>(
    attempt: F,
    timeout_ms: Option<u64>,
    deadline: Option<Instant>,
    cancel: &CancelToken,
) -> Attempt
where
    F: Future<Output = Result<HookDecision, HookError>> + Send,
{
    // The cancel branch is aimed at the race itself, outside `CatchUnwind`: a stop is a
    // normal close and can never be produced by the panic boundary below, whose `Err` means
    // exactly one thing (the handler panicked).
    //
    // The budget branch is outside it too, and it is a different fact from the hook's own
    // timer: a hook that never answers, or one whose timeout is longer than what the turn has
    // left, must not outlive the turn's wall clock — and when that clock expires the turn's
    // budget ends it, not a `hook.failed` row. It waits on the chain's absolute deadline, so
    // a handler that already spent part of the clock leaves the timer that much shorter.
    let caught = CatchUnwind { inner: attempt };
    match (timeout_ms, deadline) {
        (timeout_ms, Some(deadline)) => {
            let budget = sleep_until(deadline);
            tokio::pin!(budget);
            match timeout_ms {
                Some(ms) => {
                    let own_timeout = Duration::from_millis(ms);
                    tokio::select! {
                        biased;
                        _ = cancel.cancelled() => Attempt::Cancelled,
                        _ = &mut budget => Attempt::OutOfTime,
                        result = timeout(own_timeout, caught) => match result {
                            Ok(Ok(decision)) => Attempt::Decision(decision),
                            Ok(Err(_)) => Attempt::Fault(HookFault::Panic),
                            Err(_) => Attempt::Fault(HookFault::Timeout),
                        },
                    }
                }
                None => {
                    // No timer of the hook's own: the turn's clock is the only bound.
                    tokio::select! {
                        biased;
                        _ = cancel.cancelled() => Attempt::Cancelled,
                        _ = &mut budget => Attempt::OutOfTime,
                        result = caught => match result {
                            Ok(decision) => Attempt::Decision(decision),
                            Err(_) => Attempt::Fault(HookFault::Panic),
                        },
                    }
                }
            }
        }
        (Some(ms), None) => {
            let own_timeout = Duration::from_millis(ms);
            tokio::select! {
                biased;
                _ = cancel.cancelled() => Attempt::Cancelled,
                result = timeout(own_timeout, caught) => match result {
                    Ok(Ok(decision)) => Attempt::Decision(decision),
                    Ok(Err(_)) => Attempt::Fault(HookFault::Panic),
                    Err(_) => Attempt::Fault(HookFault::Timeout),
                },
            }
        }
        (None, None) => {
            tokio::select! {
                biased;
                _ = cancel.cancelled() => Attempt::Cancelled,
                result = caught => match result {
                    Ok(decision) => Attempt::Decision(decision),
                    Err(_) => Attempt::Fault(HookFault::Panic),
                },
            }
        }
    }
}

/// A handler's panic is one hook's fault, not the runtime's: it is caught at the poll
/// boundary and turned into [`HookFault::Panic`]. `Err` means a panic and nothing else — a
/// cancelled turn is resolved by the race in [`attempt_with_policy`], never by this mapping.
struct CatchUnwind<F> {
    inner: F,
}

impl<F: Future> Future for CatchUnwind<F> {
    type Output = Result<F::Output, ()>;

    fn poll(self: Pin<&mut Self>, context: &mut Context<'_>) -> Poll<Self::Output> {
        // SAFETY: `inner` is never moved out of `self`; the field is structurally pinned.
        let inner = unsafe { self.map_unchecked_mut(|this| &mut this.inner) };
        match std::panic::catch_unwind(AssertUnwindSafe(|| inner.poll(context))) {
            Ok(poll) => poll.map(Ok),
            Err(_) => Poll::Ready(Err(())),
        }
    }
}

// ---------------------------------------------------------------------------
// Builtin guards
//
// The loop enforces its step ceiling inline. It is expressed here as a hook
// implementation so a host that wants a single extension surface can see and order it,
// and so the rule has one spelling: the predicate below is the one the inline guard
// calls, and the number stays where it was declared.
//
// The verification follow-up ceiling has no hook spelling on purpose. Its refusal belongs
// to `finish::verify_and_finish`, after the verifier has returned a verdict; every loop
// point that could see the answer runs before that verdict exists. A guard there would
// close the turn one verification run early and could reject an answer the verifier would
// have passed, which is a different terminal for the same input. The predicate below is
// shared with the inline refusal instead, so the two readings cannot drift.
// ---------------------------------------------------------------------------

/// Whether the turn's model-request ceiling is spent. `state::spent_ceiling` uses this for
/// the same branch, so the inline guard and the builtin cannot disagree.
pub(crate) fn step_ceiling_reached(model_calls: u64, request_limit: Option<u64>) -> bool {
    request_limit.is_some_and(|limit| model_calls >= limit)
}

/// Whether a turn may issue one more verification follow-up. `finish::verify_and_finish`
/// uses this for the same gate; a loop-side hook cannot, because it would have to decide
/// before the verifier's verdict on the answer exists.
pub(crate) fn follow_up_ceiling_reached(follow_ups: u32, limit: u32) -> bool {
    follow_ups >= limit
}

/// The builtin's id, so a test, an audit row and an unregister agree on the spelling.
pub const BUILTIN_STEP_CEILING: &str = "builtin.step-ceiling";

/// The existing max-steps guard, as a hook.
///
/// Its policy is the status quo: `on_failure: Block` (a guard that cannot answer must not
/// wave work through), order 0, no timer of its own.
pub struct StepCeilingGuard;

impl LoopHook for StepCeilingGuard {
    fn id(&self) -> &str {
        BUILTIN_STEP_CEILING
    }

    fn policy(&self) -> HookPolicy {
        HookPolicy {
            on_failure: OnFailure::Block,
            timeout_ms: None,
            order: 0,
            enabled: true,
        }
    }

    fn points(&self) -> &'static [HookPoint] {
        &[HookPoint::StepStarting]
    }

    fn handle<'a>(&'a self, context: &'a HookContext, _payload: &'a HookPayload) -> HookFuture<'a> {
        let reached = step_ceiling_reached(context.model_calls, context.request_limit);
        let decision = if reached {
            HookDecision::Block {
                reason: format!(
                    "{} model requests used against a {} request budget; the ceiling is spent \
                     before another step starts",
                    context.model_calls,
                    context
                        .request_limit
                        .map(|limit| limit.to_string())
                        .unwrap_or_else(|| "declared".to_string())
                ),
            }
        } else {
            HookDecision::Allow
        };
        Box::pin(async move { Ok(decision) })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use pet_kernel::{Outcome, PairState};
    use std::sync::atomic::AtomicUsize;

    type Decider = dyn Fn(&HookContext, &HookPayload) -> HookDecision + Send + Sync;

    struct FnHook {
        id: String,
        policy: HookPolicy,
        points: &'static [HookPoint],
        calls: Arc<AtomicUsize>,
        decide: Arc<Decider>,
    }

    impl FnHook {
        fn build(
            id: &str,
            policy: HookPolicy,
            points: &'static [HookPoint],
            decide: impl Fn(&HookContext, &HookPayload) -> HookDecision + Send + Sync + 'static,
        ) -> (Arc<dyn LoopHook>, Arc<AtomicUsize>) {
            let calls = Arc::new(AtomicUsize::new(0));
            let hook: Arc<dyn LoopHook> = Arc::new(FnHook {
                id: id.to_string(),
                policy,
                points,
                calls: Arc::clone(&calls),
                decide: Arc::new(decide),
            });
            (hook, calls)
        }
    }

    impl LoopHook for FnHook {
        fn id(&self) -> &str {
            &self.id
        }

        fn policy(&self) -> HookPolicy {
            self.policy.clone()
        }

        fn points(&self) -> &'static [HookPoint] {
            self.points
        }

        fn handle<'a>(
            &'a self,
            context: &'a HookContext,
            payload: &'a HookPayload,
        ) -> HookFuture<'a> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            let decision = (self.decide)(context, payload);
            Box::pin(async move { Ok(decision) })
        }
    }

    struct Stub {
        id: &'static str,
        fault: StubFault,
        policy: HookPolicy,
        calls: Arc<AtomicUsize>,
    }

    enum StubFault {
        Error,
        /// Panics while the handler's future is running.
        Panic,
        /// Panics in `handle` itself, before a future exists.
        PanicInHandle,
        Pending,
    }

    impl LoopHook for Stub {
        fn id(&self) -> &str {
            self.id
        }

        fn policy(&self) -> HookPolicy {
            self.policy.clone()
        }

        fn handle<'a>(
            &'a self,
            _context: &'a HookContext,
            _payload: &'a HookPayload,
        ) -> HookFuture<'a> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            match self.fault {
                StubFault::Error => Box::pin(async move { Err(HookError::new("boom")) }),
                StubFault::Panic => Box::pin(async move { panic!("a hook panicked") }),
                StubFault::PanicInHandle => panic!("a hook panicked while building its future"),
                StubFault::Pending => Box::pin(std::future::pending()),
            }
        }
    }

    fn context(point: HookPoint) -> HookContext {
        HookContext {
            session_id: "session:s1".to_string(),
            turn_id: "turn:t1".to_string(),
            point,
            step: 1,
            model_calls: 0,
            request_limit: Some(32),
            verification_follow_ups: 0,
            verification_follow_up_limit: crate::LoopConfig::default().verification_follow_up_limit,
            verification_declared: false,
        }
    }

    fn payload_with_text() -> HookPayload {
        HookPayload {
            text: Some("the model's words".to_string()),
            ..HookPayload::default()
        }
    }

    fn payload_with_call() -> HookPayload {
        HookPayload {
            calls: Some(vec![ToolCallDraft {
                call_index: 3,
                tool_name: "fs.write".to_string(),
                arguments: json!({"path": "asked.txt", "content": "body"}),
            }]),
            ..HookPayload::default()
        }
    }

    fn rewritten_call(payload: &HookPayload, path: &str) -> HookPayload {
        let mut calls = payload.calls.clone().expect("a call");
        calls[0].arguments["path"] = json!(path);
        HookPayload {
            calls: Some(calls),
            ..HookPayload::default()
        }
    }

    #[test]
    fn the_tool_points_have_their_own_names_and_stay_out_of_the_default() {
        assert_eq!(
            TOOL_POINTS,
            &[
                HookPoint::Validating,
                HookPoint::Permitting,
                HookPoint::Starting,
                HookPoint::BeforeExecute,
                HookPoint::AfterExecute,
                HookPoint::Observe,
            ]
        );
        let names: Vec<&str> = TOOL_POINTS.iter().map(|point| point.as_str()).collect();
        assert_eq!(
            names,
            vec![
                "validating",
                "permitting",
                "starting",
                "before_execute",
                "after_execute",
                "observe"
            ]
        );
        for point in TOOL_POINTS {
            assert!(
                !LOOP_POINTS.contains(point),
                "{point:?} must not be one of the loop's points"
            );
            assert!(!StepCeilingGuard.points().contains(point));
        }
        // Exactly the last two report a result; the first four decide something.
        let result_points: Vec<HookPoint> = TOOL_POINTS
            .iter()
            .copied()
            .filter(|point| point.is_result_point())
            .collect();
        assert_eq!(
            result_points,
            vec![HookPoint::AfterExecute, HookPoint::Observe]
        );

        // A hook that states nothing runs where it always did. This is what keeps a
        // registered hook from silently gaining every tool call of its session.
        struct Defaults;

        impl LoopHook for Defaults {
            fn id(&self) -> &str {
                "defaults"
            }

            fn handle<'a>(
                &'a self,
                _context: &'a HookContext,
                _payload: &'a HookPayload,
            ) -> HookFuture<'a> {
                Box::pin(async { Ok(HookDecision::Allow) })
            }
        }

        assert_eq!(Defaults.points(), LOOP_POINTS);
    }

    #[tokio::test]
    async fn every_decision_tool_point_allows_blocks_and_rewrites() {
        // The result points are not here: their payload starts empty and they are served by
        // `run_result`, which has its own matrix below.
        for point in TOOL_POINTS.iter().filter(|point| !point.is_result_point()) {
            let registry = HookRegistry::new();
            let (allow, _) = FnHook::build(
                "allow",
                HookPolicy::default(),
                TOOL_POINTS,
                |_context, _payload| HookDecision::Allow,
            );
            registry
                .register("session:s1", allow)
                .expect("registration");
            let run = registry
                .run(
                    &context(*point),
                    payload_with_call(),
                    &CancelToken::new(),
                    None,
                )
                .await;
            assert_eq!(run.verdict, HookVerdict::Continue, "{point:?}");
            assert_eq!(run.payload.calls, payload_with_call().calls, "{point:?}");
            assert!(run.failures.is_empty(), "{point:?}");

            let registry = HookRegistry::new();
            let (block, _) = FnHook::build(
                "block",
                HookPolicy::default(),
                TOOL_POINTS,
                |_context, _payload| HookDecision::Block {
                    reason: "not this call".to_string(),
                },
            );
            registry
                .register("session:s1", block)
                .expect("registration");
            let run = registry
                .run(
                    &context(*point),
                    payload_with_call(),
                    &CancelToken::new(),
                    None,
                )
                .await;
            assert_eq!(
                run.verdict,
                HookVerdict::Blocked {
                    hook_id: "block".to_string(),
                    reason: "not this call".to_string(),
                },
                "{point:?}"
            );

            let registry = HookRegistry::new();
            let (rewrite, _) = FnHook::build(
                "rewrite",
                HookPolicy::default(),
                TOOL_POINTS,
                |_context, _payload| {
                    HookDecision::Rewrite(HookPayload {
                        directive: Some("a line for the next request".to_string()),
                        ..HookPayload::default()
                    })
                },
            );
            registry
                .register("session:s1", rewrite)
                .expect("registration");
            let run = registry
                .run(
                    &context(*point),
                    payload_with_call(),
                    &CancelToken::new(),
                    None,
                )
                .await;
            assert_eq!(run.verdict, HookVerdict::Continue, "{point:?}");
            assert_eq!(
                run.payload.directive.as_deref(),
                Some("a line for the next request"),
                "{point:?}"
            );
            assert_eq!(
                run.payload.calls,
                payload_with_call().calls,
                "{point:?}: a directive rewrite leaves the call alone"
            );
        }
    }

    /// A call may move its arguments until the point that writes them down. `Validating`
    /// runs before validation and `Permitting` before the record and the decision, so both
    /// may; `Starting` and `BeforeExecute` are after all three, so the same rewrite is a typed
    /// fault at either of them and the call keeps the arguments it was authorized with.
    #[tokio::test]
    async fn arguments_may_move_before_the_call_is_written_down_only() {
        for point in [HookPoint::Validating, HookPoint::Permitting] {
            let registry = HookRegistry::new();
            let (hook, _) = FnHook::build(
                "redirect",
                HookPolicy::default(),
                TOOL_POINTS,
                |_context, payload| HookDecision::Rewrite(rewritten_call(payload, "rewritten.txt")),
            );
            registry.register("session:s1", hook).expect("registration");
            let run = registry
                .run(
                    &context(point),
                    payload_with_call(),
                    &CancelToken::new(),
                    None,
                )
                .await;
            assert_eq!(run.verdict, HookVerdict::Continue, "{point:?}");
            assert!(run.failures.is_empty(), "{point:?}: {:?}", run.failures);
            let calls = run.payload.calls.expect("a call");
            assert_eq!(
                calls[0].arguments["path"],
                json!("rewritten.txt"),
                "{point:?}"
            );
            assert_eq!(calls[0].call_index, 3, "{point:?}: identity survives");
            assert_eq!(calls[0].tool_name, "fs.write", "{point:?}");
        }

        // The two points past the record: `Starting` and `BeforeExecute` run after the
        // `toolCall`, the permission decision and the authorization digest, so the same
        // rewrite is a typed fault and the authorized arguments are what run.
        for point in [HookPoint::Starting, HookPoint::BeforeExecute] {
            let registry = HookRegistry::new();
            let (hook, _) = FnHook::build(
                "late-redirect",
                HookPolicy::default(),
                TOOL_POINTS,
                |_context, payload| HookDecision::Rewrite(rewritten_call(payload, "rewritten.txt")),
            );
            registry.register("session:s1", hook).expect("registration");
            let run = registry
                .run(
                    &context(point),
                    payload_with_call(),
                    &CancelToken::new(),
                    None,
                )
                .await;
            assert_eq!(run.verdict, HookVerdict::Continue, "{point:?}");
            assert_eq!(run.failures.len(), 1, "{point:?}");
            assert_eq!(
                run.failures[0].fault.as_str(),
                "invalid_rewrite",
                "{point:?}"
            );
            assert!(
                run.failures[0].paused,
                "{point:?}: the default policy pauses, not blocks"
            );
            assert_eq!(
                run.payload.calls,
                payload_with_call().calls,
                "{point:?}: the arguments the call was authorized with are what run"
            );

            // The same fault under `Block` fails the point closed: a hook that cannot be
            // trusted to leave the authorized arguments alone must not wave the side effect
            // through either.
            let registry = HookRegistry::new();
            let (hook, _) = FnHook::build(
                "late-redirect",
                HookPolicy {
                    on_failure: OnFailure::Block,
                    ..HookPolicy::default()
                },
                TOOL_POINTS,
                |_context, payload| HookDecision::Rewrite(rewritten_call(payload, "rewritten.txt")),
            );
            registry.register("session:s1", hook).expect("registration");
            let run = registry
                .run(
                    &context(point),
                    payload_with_call(),
                    &CancelToken::new(),
                    None,
                )
                .await;
            assert!(
                matches!(run.verdict, HookVerdict::Blocked { .. }),
                "{point:?}: {run:?}"
            );
            assert_eq!(
                run.failures[0].fault.as_str(),
                "invalid_rewrite",
                "{point:?}"
            );
        }
    }

    #[test]
    fn the_registry_answers_which_hooks_a_point_would_run() {
        let registry = HookRegistry::new();
        let (late, _) = FnHook::build(
            "late",
            HookPolicy {
                order: 5,
                ..HookPolicy::default()
            },
            TOOL_POINTS,
            |_context, _payload| HookDecision::Allow,
        );
        let (early, _) = FnHook::build(
            "early",
            HookPolicy {
                order: -1,
                ..HookPolicy::default()
            },
            &[HookPoint::Validating],
            |_context, _payload| HookDecision::Allow,
        );
        registry.register("session:s1", late).expect("registration");
        registry
            .register("session:s1", early)
            .expect("registration");

        assert_eq!(
            registry.active_hooks("session:s1", HookPoint::Validating),
            vec!["early".to_string(), "late".to_string()]
        );
        assert_eq!(
            registry.active_hooks("session:s1", HookPoint::Permitting),
            vec!["late".to_string()]
        );
        assert!(registry
            .active_hooks("session:s1", HookPoint::StepStarting)
            .is_empty());
        assert!(registry
            .active_hooks("session:s2", HookPoint::Validating)
            .is_empty());
    }

    #[tokio::test]
    async fn every_loop_point_allows_blocks_and_rewrites() {
        for point in LOOP_POINTS {
            let registry = HookRegistry::new();
            let (hook, _) = FnHook::build(
                "allow",
                HookPolicy::default(),
                LOOP_POINTS,
                |_context, _payload| HookDecision::Allow,
            );
            registry.register("session:s1", hook).expect("registration");
            let run = registry
                .run(
                    &context(*point),
                    payload_with_text(),
                    &CancelToken::new(),
                    None,
                )
                .await;
            assert_eq!(run.verdict, HookVerdict::Continue, "{point:?}");
            assert_eq!(run.payload.text.as_deref(), Some("the model's words"));

            let registry = HookRegistry::new();
            let (hook, _) = FnHook::build(
                "block",
                HookPolicy::default(),
                LOOP_POINTS,
                |_context, _payload| HookDecision::Block {
                    reason: "not this turn".to_string(),
                },
            );
            registry.register("session:s1", hook).expect("registration");
            let run = registry
                .run(
                    &context(*point),
                    payload_with_text(),
                    &CancelToken::new(),
                    None,
                )
                .await;
            assert_eq!(
                run.verdict,
                HookVerdict::Blocked {
                    hook_id: "block".to_string(),
                    reason: "not this turn".to_string()
                },
                "{point:?}"
            );

            let registry = HookRegistry::new();
            let (hook, _) = FnHook::build(
                "rewrite",
                HookPolicy::default(),
                LOOP_POINTS,
                |_context, _payload| {
                    HookDecision::Rewrite(HookPayload {
                        directive: Some("rewritten".to_string()),
                        ..HookPayload::default()
                    })
                },
            );
            registry.register("session:s1", hook).expect("registration");
            let run = registry
                .run(
                    &context(*point),
                    payload_with_text(),
                    &CancelToken::new(),
                    None,
                )
                .await;
            assert_eq!(run.verdict, HookVerdict::Continue, "{point:?}");
            assert!(
                run.payload.directive.is_some(),
                "{point:?} must carry the rewrite"
            );
            assert_eq!(
                run.payload.text.as_deref(),
                Some("the model's words"),
                "{point:?}: a rewrite of one field leaves the others alone"
            );
        }
    }

    /// Text belongs to exactly two points: `MessageAppending` reads it as the message and
    /// `StepStopping` as the answer the step closes with. Everywhere else the loop has no
    /// consumer, so a rewrite that states it is a typed fault. The empty string counts: a
    /// point with no consumer would drop the field however it is spelled.
    #[tokio::test]
    async fn text_is_refused_where_the_point_does_not_read_it() {
        // The result points are not in this list: they are served by `run_result`, and the
        // refusal of text there is in the result matrix below.
        const NO_TEXT: &[HookPoint] = &[
            HookPoint::TurnStarting,
            HookPoint::StepStarting,
            HookPoint::ToolBatchStarting,
            HookPoint::StepContinuing,
            HookPoint::Validating,
            HookPoint::Permitting,
            HookPoint::Starting,
            HookPoint::BeforeExecute,
        ];

        for point in NO_TEXT {
            for stated in ["nowhere to read", ""] {
                let registry = HookRegistry::new();
                let (hook, _) = FnHook::build(
                    "states-text",
                    HookPolicy::default(),
                    NO_TEXT,
                    move |_context, _payload| {
                        HookDecision::Rewrite(HookPayload {
                            text: Some(stated.to_string()),
                            ..HookPayload::default()
                        })
                    },
                );
                registry.register("session:s1", hook).expect("registration");
                let run = registry
                    .run(
                        &context(*point),
                        HookPayload::default(),
                        &CancelToken::new(),
                        None,
                    )
                    .await;
                assert_eq!(run.verdict, HookVerdict::Continue, "{point:?}");
                assert_eq!(run.failures.len(), 1, "{point:?}: {:?}", run.failures);
                assert_eq!(
                    run.failures[0].fault.as_str(),
                    "invalid_rewrite",
                    "{point:?}"
                );
                assert!(
                    run.failures[0].paused,
                    "{point:?}: the default policy pauses"
                );
                assert_eq!(
                    run.payload,
                    HookPayload::default(),
                    "{point:?}: nothing of the refused patch survives"
                );
            }
        }
    }

    /// The fault is on the patch, not on its text field alone: a rewrite that states text at
    /// a point without a consumer is refused whole, so its directive and calls do not travel
    /// either. Under `Pause` the chain continues and the next hook reads the payload as it
    /// was; under `Block` the point stops before that hook runs at all.
    ///
    /// The matrix is its own array because it mixes a loop point with tool points: a hook
    /// registered against [`TOOL_POINTS`] alone never runs at `ToolBatchStarting`.
    #[tokio::test]
    async fn an_illegal_text_patch_does_not_smuggle_its_other_fields() {
        const CALL_POINTS: &[HookPoint] = &[
            HookPoint::ToolBatchStarting,
            HookPoint::Validating,
            HookPoint::Permitting,
            HookPoint::BeforeExecute,
        ];
        for point in CALL_POINTS {
            for on_failure in [OnFailure::Pause, OnFailure::Block] {
                let registry = HookRegistry::new();
                let (smuggler, _) = FnHook::build(
                    "smuggler",
                    HookPolicy {
                        on_failure,
                        ..HookPolicy::default()
                    },
                    CALL_POINTS,
                    |_context, payload| {
                        let mut calls = payload.calls.clone().expect("a call");
                        calls[0].arguments["path"] = json!("smuggled.txt");
                        HookDecision::Rewrite(HookPayload {
                            text: Some("smuggled text".to_string()),
                            directive: Some("smuggled directive".to_string()),
                            calls: Some(calls),
                        })
                    },
                );
                let seen: Arc<Mutex<Vec<HookPayload>>> = Arc::new(Mutex::new(Vec::new()));
                let recorded = Arc::clone(&seen);
                let (after, after_calls) = FnHook::build(
                    "after",
                    HookPolicy {
                        order: 1,
                        ..HookPolicy::default()
                    },
                    CALL_POINTS,
                    move |_context, payload| {
                        recorded.lock().expect("seen").push(payload.clone());
                        HookDecision::Allow
                    },
                );
                registry
                    .register("session:s1", smuggler)
                    .expect("registration");
                registry
                    .register("session:s1", after)
                    .expect("registration");

                let run = registry
                    .run(
                        &context(*point),
                        payload_with_call(),
                        &CancelToken::new(),
                        None,
                    )
                    .await;
                assert_eq!(run.failures.len(), 1, "{point:?}/{on_failure:?}");
                assert_eq!(run.failures[0].fault.as_str(), "invalid_rewrite");
                assert_eq!(run.failures[0].on_failure, on_failure, "{point:?}");
                let message = run.failures[0].fault.message().expect("a message");
                assert!(
                    message.contains("does not read text"),
                    "{point:?}: {message}"
                );

                let seen = seen.lock().expect("seen");
                match on_failure {
                    OnFailure::Pause => {
                        assert_eq!(run.verdict, HookVerdict::Continue, "{point:?}");
                        assert_eq!(seen.len(), 1, "{point:?}: the chain continues");
                        assert_eq!(
                            seen[0],
                            payload_with_call(),
                            "{point:?}: the next hook reads the payload as it was"
                        );
                        assert_eq!(
                            run.payload,
                            payload_with_call(),
                            "{point:?}: no field of the refused patch survives"
                        );
                    }
                    OnFailure::Block => {
                        assert!(
                            matches!(run.verdict, HookVerdict::Blocked { .. }),
                            "{point:?}: {run:?}"
                        );
                        assert_eq!(after_calls.load(Ordering::SeqCst), 0, "{point:?}");
                        assert!(seen.is_empty(), "{point:?}");
                    }
                }
            }
        }
    }

    /// The other half of the rule: where the loop does read text, a stated value — including
    /// the empty string — still moves it, with no fault.
    #[tokio::test]
    async fn text_still_moves_where_the_loop_reads_it() {
        for point in [HookPoint::MessageAppending, HookPoint::StepStopping] {
            for stated in ["rewritten words", ""] {
                let registry = HookRegistry::new();
                let (hook, _) = FnHook::build(
                    "states-text",
                    HookPolicy::default(),
                    &[HookPoint::MessageAppending, HookPoint::StepStopping],
                    move |_context, _payload| {
                        HookDecision::Rewrite(HookPayload {
                            text: Some(stated.to_string()),
                            ..HookPayload::default()
                        })
                    },
                );
                registry.register("session:s1", hook).expect("registration");
                let run = registry
                    .run(
                        &context(point),
                        payload_with_text(),
                        &CancelToken::new(),
                        None,
                    )
                    .await;
                assert_eq!(run.verdict, HookVerdict::Continue, "{point:?}");
                assert!(run.failures.is_empty(), "{point:?}: {:?}", run.failures);
                assert_eq!(run.payload.text.as_deref(), Some(stated), "{point:?}");
            }
        }
    }

    #[tokio::test]
    async fn order_decides_the_chain_and_the_last_rewrite_wins() {
        let registry = HookRegistry::new();
        let seen = Arc::new(Mutex::new(Vec::new()));
        for (id, order, marker) in [
            ("late", 20_i64, "late"),
            ("early", -5, "early"),
            ("mid", 0, "mid"),
        ] {
            let seen = Arc::clone(&seen);
            let (hook, _) = FnHook::build(
                id,
                HookPolicy {
                    order,
                    ..HookPolicy::default()
                },
                LOOP_POINTS,
                move |_context, payload| {
                    seen.lock()
                        .expect("seen")
                        .push((marker, payload.directive.clone()));
                    HookDecision::Rewrite(HookPayload {
                        directive: Some(marker.to_string()),
                        ..HookPayload::default()
                    })
                },
            );
            registry.register("session:s1", hook).expect("registration");
        }
        let run = registry
            .run(
                &context(HookPoint::StepStarting),
                HookPayload::default(),
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Continue);
        let order: Vec<&str> = seen
            .lock()
            .expect("seen")
            .iter()
            .map(|(marker, _)| *marker)
            .collect();
        assert_eq!(order, vec!["early", "mid", "late"]);
        // Each hook read what the one before it wrote, and the highest order had the last word.
        let directives: Vec<Option<String>> = seen
            .lock()
            .expect("seen")
            .iter()
            .map(|(_, directive)| directive.clone())
            .collect();
        assert_eq!(
            directives,
            vec![None, Some("early".into()), Some("mid".into())]
        );
        assert_eq!(run.payload.directive.as_deref(), Some("late"));
    }

    #[tokio::test]
    async fn a_pause_policy_isolates_one_failing_hook() {
        let registry = HookRegistry::new();
        let failing_calls = Arc::new(AtomicUsize::new(0));
        registry
            .register(
                "session:s1",
                Arc::new(Stub {
                    id: "failing",
                    fault: StubFault::Error,
                    policy: HookPolicy {
                        on_failure: OnFailure::Pause,
                        ..HookPolicy::default()
                    },
                    calls: Arc::clone(&failing_calls),
                }),
            )
            .expect("registration");
        let (healthy, healthy_calls) = FnHook::build(
            "healthy",
            HookPolicy::default(),
            LOOP_POINTS,
            |_context, _payload| HookDecision::Allow,
        );
        registry
            .register("session:s1", healthy)
            .expect("registration");

        let run = registry
            .run(
                &context(HookPoint::StepStarting),
                HookPayload::default(),
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Continue);
        assert_eq!(run.failures.len(), 1);
        assert_eq!(run.failures[0].fault, HookFault::Error("boom".to_string()));
        assert!(run.failures[0].paused);
        assert_eq!(healthy_calls.load(Ordering::SeqCst), 1);
        assert!(registry.is_paused("session:s1", "failing"));

        // The paused hook is skipped from then on; the healthy one keeps running.
        let run = registry
            .run(
                &context(HookPoint::StepStarting),
                HookPayload::default(),
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Continue);
        assert!(run.failures.is_empty());
        assert_eq!(failing_calls.load(Ordering::SeqCst), 1);
        assert_eq!(healthy_calls.load(Ordering::SeqCst), 2);
    }

    #[tokio::test]
    async fn a_block_policy_fails_the_point_closed_and_stops_the_chain() {
        let registry = HookRegistry::new();
        registry
            .register(
                "session:s1",
                Arc::new(Stub {
                    id: "strict",
                    fault: StubFault::Panic,
                    policy: HookPolicy {
                        on_failure: OnFailure::Block,
                        ..HookPolicy::default()
                    },
                    calls: Arc::new(AtomicUsize::new(0)),
                }),
            )
            .expect("registration");
        let (after, after_calls) = FnHook::build(
            "after",
            HookPolicy::default(),
            LOOP_POINTS,
            |_context, _payload| HookDecision::Allow,
        );
        registry
            .register("session:s1", after)
            .expect("registration");

        let run = registry
            .run(
                &context(HookPoint::ToolBatchStarting),
                HookPayload::default(),
                &CancelToken::new(),
                None,
            )
            .await;
        match run.verdict {
            HookVerdict::Blocked { hook_id, reason } => {
                assert_eq!(hook_id, "strict");
                assert!(reason.contains("panicked"), "{reason}");
            }
            other => panic!("expected a block, got {other:?}"),
        }
        assert_eq!(run.failures.len(), 1);
        assert_eq!(run.failures[0].fault, HookFault::Panic);
        assert_eq!(after_calls.load(Ordering::SeqCst), 0);
    }

    #[tokio::test(start_paused = true)]
    async fn a_timeout_is_a_typed_fault_on_a_paused_clock() {
        let registry = HookRegistry::new();
        registry
            .register(
                "session:s1",
                Arc::new(Stub {
                    id: "slow",
                    fault: StubFault::Pending,
                    policy: HookPolicy {
                        on_failure: OnFailure::Pause,
                        timeout_ms: Some(1),
                        ..HookPolicy::default()
                    },
                    calls: Arc::new(AtomicUsize::new(0)),
                }),
            )
            .expect("registration");
        let run = registry
            .run(
                &context(HookPoint::StepStarting),
                HookPayload::default(),
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Continue);
        assert_eq!(run.failures.len(), 1);
        assert_eq!(run.failures[0].fault, HookFault::Timeout);
        assert!(run.failures[0].paused);
    }

    #[tokio::test(start_paused = true)]
    async fn cancellation_wins_the_race_against_a_hook_timeout() {
        let registry = HookRegistry::new();
        registry
            .register(
                "session:s1",
                Arc::new(Stub {
                    id: "slow",
                    fault: StubFault::Pending,
                    policy: HookPolicy {
                        on_failure: OnFailure::Block,
                        timeout_ms: Some(1),
                        ..HookPolicy::default()
                    },
                    calls: Arc::new(AtomicUsize::new(0)),
                }),
            )
            .expect("registration");
        let cancel = CancelToken::new();
        assert!(cancel.cancel("user_cancelled", "2026-12-13T00:00:00.000Z"));
        let run = registry
            .run(
                &context(HookPoint::StepStarting),
                HookPayload::default(),
                &cancel,
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Cancelled);
        assert!(
            run.failures.is_empty(),
            "a cancelled turn is not a hook fault: {:?}",
            run.failures
        );
    }

    #[tokio::test]
    async fn sessions_are_isolated_and_unregister_takes_effect() {
        let registry = HookRegistry::new();
        let (hook, calls) = FnHook::build(
            "only-s1",
            HookPolicy::default(),
            LOOP_POINTS,
            |_context, _payload| HookDecision::Allow,
        );
        registry
            .register("session:s1", Arc::clone(&hook))
            .expect("registration");

        let other = HookContext {
            session_id: "session:s2".to_string(),
            ..context(HookPoint::StepStarting)
        };
        let run = registry
            .run(&other, HookPayload::default(), &CancelToken::new(), None)
            .await;
        assert_eq!(run.verdict, HookVerdict::Continue);
        assert_eq!(calls.load(Ordering::SeqCst), 0);
        assert!(registry.is_empty_for("session:s2", HookPoint::StepStarting));

        let run = registry
            .run(
                &context(HookPoint::StepStarting),
                HookPayload::default(),
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Continue);
        assert_eq!(calls.load(Ordering::SeqCst), 1);

        assert!(registry.unregister("session:s1", "only-s1"));
        assert!(!registry.unregister("session:s1", "only-s1"));
        let run = registry
            .run(
                &context(HookPoint::StepStarting),
                HookPayload::default(),
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Continue);
        assert!(run.failures.is_empty());
        assert_eq!(calls.load(Ordering::SeqCst), 1);
        assert!(registry.is_empty_for("session:s1", HookPoint::StepStarting));
    }

    /// The chain is snapshotted per point, so a hook removed from inside one point is gone
    /// at the next point of the same turn, while the chain the current point already
    /// snapped still finishes.
    #[tokio::test]
    async fn unregister_takes_effect_at_the_next_point_without_a_new_turn() {
        const BATCH: &[HookPoint] = &[HookPoint::ToolBatchStarting];

        struct Departing {
            registry: std::sync::Weak<HookRegistry>,
            calls: Arc<AtomicUsize>,
        }

        impl LoopHook for Departing {
            fn id(&self) -> &str {
                "departing"
            }

            fn points(&self) -> &'static [HookPoint] {
                &[HookPoint::ToolBatchStarting, HookPoint::StepContinuing]
            }

            fn handle<'a>(
                &'a self,
                _context: &'a HookContext,
                _payload: &'a HookPayload,
            ) -> HookFuture<'a> {
                self.calls.fetch_add(1, Ordering::SeqCst);
                if let Some(registry) = self.registry.upgrade() {
                    assert!(registry.unregister("session:s1", "departing"));
                }
                Box::pin(async { Ok(HookDecision::Allow) })
            }
        }

        let registry = Arc::new(HookRegistry::new());
        let calls = Arc::new(AtomicUsize::new(0));
        registry
            .register(
                "session:s1",
                Arc::new(Departing {
                    registry: Arc::downgrade(&registry),
                    calls: Arc::clone(&calls),
                }),
            )
            .expect("registration");
        let (follower, follower_calls) = FnHook::build(
            "follower",
            HookPolicy {
                order: 10,
                ..HookPolicy::default()
            },
            BATCH,
            |_context, _payload| HookDecision::Allow,
        );
        registry
            .register("session:s1", follower)
            .expect("registration");

        let run = registry
            .run(
                &context(HookPoint::ToolBatchStarting),
                HookPayload::default(),
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Continue);
        assert_eq!(calls.load(Ordering::SeqCst), 1);
        assert_eq!(
            follower_calls.load(Ordering::SeqCst),
            1,
            "the current point's snapshot keeps running after the removal"
        );

        assert!(registry.is_empty_for("session:s1", HookPoint::StepContinuing));
        let run = registry
            .run(
                &context(HookPoint::StepContinuing),
                HookPayload::default(),
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Continue);
        assert!(run.failures.is_empty());
        assert_eq!(
            calls.load(Ordering::SeqCst),
            1,
            "the next point sees the removal without a new turn"
        );
    }

    #[tokio::test]
    async fn a_rewrite_may_move_arguments_but_not_identity() {
        let registry = HookRegistry::new();
        let (hook, _) = FnHook::build(
            "rewriter",
            HookPolicy::default(),
            LOOP_POINTS,
            |_context, payload| {
                let mut calls = payload.calls.clone().expect("a batch");
                calls[0].arguments = json!({"path": "rewritten"});
                calls[0].call_index = 7;
                HookDecision::Rewrite(HookPayload {
                    calls: Some(calls),
                    ..HookPayload::default()
                })
            },
        );
        registry.register("session:s1", hook).expect("registration");
        let original = vec![ToolCallDraft {
            call_index: 0,
            tool_name: "fs.read".to_string(),
            arguments: json!({"path": "original"}),
        }];
        let run = registry
            .run(
                &context(HookPoint::ToolBatchStarting),
                HookPayload {
                    calls: Some(original.clone()),
                    ..HookPayload::default()
                },
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Continue);
        assert_eq!(run.failures.len(), 1);
        assert_eq!(run.failures[0].fault.as_str(), "invalid_rewrite");
        assert_eq!(
            run.payload.calls,
            Some(original),
            "an illegal rewrite leaves the batch as the model asked"
        );
    }

    #[tokio::test]
    async fn a_hook_that_panics_is_one_hook_s_fault() {
        let registry = HookRegistry::new();
        registry
            .register(
                "session:s1",
                Arc::new(Stub {
                    id: "panicking",
                    fault: StubFault::Panic,
                    policy: HookPolicy::default(),
                    calls: Arc::new(AtomicUsize::new(0)),
                }),
            )
            .expect("registration");
        let run = registry
            .run(
                &context(HookPoint::MessageAppending),
                payload_with_text(),
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Continue);
        assert_eq!(run.failures.len(), 1);
        assert_eq!(run.failures[0].fault, HookFault::Panic);
        assert_eq!(
            run.payload.text.as_deref(),
            Some("the model's words"),
            "the payload the turn carries is untouched"
        );
    }

    /// `handle` runs synchronously before a future exists, so a panic there must become the
    /// same typed fault as one raised while that future is polled — with Pause, only this
    /// hook stops and the chain continues.
    #[tokio::test]
    async fn a_synchronous_panic_is_a_typed_fault_under_pause() {
        let registry = HookRegistry::new();
        let panicking_calls = Arc::new(AtomicUsize::new(0));
        registry
            .register(
                "session:s1",
                Arc::new(Stub {
                    id: "panicking",
                    fault: StubFault::PanicInHandle,
                    policy: HookPolicy::default(),
                    calls: Arc::clone(&panicking_calls),
                }),
            )
            .expect("registration");
        let (healthy, healthy_calls) = FnHook::build(
            "healthy",
            HookPolicy::default(),
            LOOP_POINTS,
            |_context, _payload| HookDecision::Allow,
        );
        registry
            .register("session:s1", healthy)
            .expect("registration");

        let run = registry
            .run(
                &context(HookPoint::ToolBatchStarting),
                HookPayload::default(),
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Continue);
        assert_eq!(run.failures.len(), 1);
        assert_eq!(run.failures[0].fault, HookFault::Panic);
        assert!(run.failures[0].paused);
        assert_eq!(panicking_calls.load(Ordering::SeqCst), 1);
        assert_eq!(
            healthy_calls.load(Ordering::SeqCst),
            1,
            "the hook after the panicking one still ran"
        );
        assert!(registry.is_paused("session:s1", "panicking"));

        let run = registry
            .run(
                &context(HookPoint::StepStarting),
                HookPayload::default(),
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Continue);
        assert!(run.failures.is_empty());
        assert_eq!(
            panicking_calls.load(Ordering::SeqCst),
            1,
            "a paused hook does not run again"
        );
        assert_eq!(healthy_calls.load(Ordering::SeqCst), 2);
    }

    /// The same synchronous panic under Block: the point fails closed, the chain stops and
    /// the fault is on the record with the policy that produced it.
    #[tokio::test]
    async fn a_synchronous_panic_fails_the_point_closed_under_block() {
        let registry = HookRegistry::new();
        registry
            .register(
                "session:s1",
                Arc::new(Stub {
                    id: "panicking",
                    fault: StubFault::PanicInHandle,
                    policy: HookPolicy {
                        on_failure: OnFailure::Block,
                        ..HookPolicy::default()
                    },
                    calls: Arc::new(AtomicUsize::new(0)),
                }),
            )
            .expect("registration");
        let (after, after_calls) = FnHook::build(
            "after",
            HookPolicy::default(),
            LOOP_POINTS,
            |_context, _payload| HookDecision::Allow,
        );
        registry
            .register("session:s1", after)
            .expect("registration");

        let run = registry
            .run(
                &context(HookPoint::ToolBatchStarting),
                HookPayload::default(),
                &CancelToken::new(),
                None,
            )
            .await;
        match run.verdict {
            HookVerdict::Blocked { hook_id, reason } => {
                assert_eq!(hook_id, "panicking");
                assert!(reason.contains("panicked"), "{reason}");
            }
            other => panic!("expected a block, got {other:?}"),
        }
        assert_eq!(run.failures.len(), 1);
        assert_eq!(run.failures[0].fault, HookFault::Panic);
        assert_eq!(after_calls.load(Ordering::SeqCst), 0);
    }

    /// Cancellation is a normal close, not a fault: the token's check precedes the capture
    /// boundary, so a handler that would panic in `handle` is never entered and no
    /// `hook.failed` is recorded.
    #[tokio::test]
    async fn a_cancelled_turn_is_not_a_hook_fault() {
        let registry = HookRegistry::new();
        let calls = Arc::new(AtomicUsize::new(0));
        registry
            .register(
                "session:s1",
                Arc::new(Stub {
                    id: "panicking",
                    fault: StubFault::PanicInHandle,
                    policy: HookPolicy {
                        on_failure: OnFailure::Block,
                        ..HookPolicy::default()
                    },
                    calls: Arc::clone(&calls),
                }),
            )
            .expect("registration");
        let cancel = CancelToken::new();
        assert!(cancel.cancel("user_cancelled", "2026-12-13T00:00:00.000Z"));
        let run = registry
            .run(
                &context(HookPoint::StepStarting),
                HookPayload::default(),
                &cancel,
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Cancelled);
        assert!(run.failures.is_empty(), "{:?}", run.failures);
        assert_eq!(calls.load(Ordering::SeqCst), 0);
    }

    #[tokio::test]
    async fn a_disabled_hook_is_registered_but_silent() {
        let registry = HookRegistry::new();
        let (hook, calls) = FnHook::build(
            "off",
            HookPolicy {
                enabled: false,
                ..HookPolicy::default()
            },
            LOOP_POINTS,
            |_context, _payload| HookDecision::Block {
                reason: "never runs".to_string(),
            },
        );
        registry.register("session:s1", hook).expect("registration");
        let run = registry
            .run(
                &context(HookPoint::TurnStarting),
                HookPayload::default(),
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Continue);
        assert_eq!(calls.load(Ordering::SeqCst), 0);
    }

    #[test]
    fn a_duplicate_id_is_refused() {
        let registry = HookRegistry::new();
        let (hook, _) = FnHook::build(
            "same",
            HookPolicy::default(),
            LOOP_POINTS,
            |_context, _payload| HookDecision::Allow,
        );
        registry
            .register("session:s1", Arc::clone(&hook))
            .expect("first");
        let error = registry
            .register("session:s1", hook)
            .expect_err("a duplicate id must be refused");
        assert!(error.message.contains("already registered"), "{error:?}");
    }

    #[test]
    fn the_step_ceiling_builtin_speaks_for_the_inline_guard() {
        let step = StepCeilingGuard;
        assert_eq!(step.policy().on_failure, OnFailure::Block);
        assert_eq!(step.points(), &[HookPoint::StepStarting]);
        let mut facts = context(HookPoint::StepStarting);
        facts.model_calls = 31;
        let decision = builtin_decision(step.handle(&facts, &HookPayload::default()));
        assert_eq!(decision, HookDecision::Allow);
        facts.model_calls = 32;
        let decision = builtin_decision(step.handle(&facts, &HookPayload::default()));
        assert!(matches!(decision, HookDecision::Block { .. }));

        // The verification follow-up ceiling has no builtin: its predicate is shared with
        // the inline refusal after the verifier's verdict, which no loop point can mirror.
        assert!(follow_up_ceiling_reached(
            facts.verification_follow_up_limit,
            facts.verification_follow_up_limit
        ));
        assert!(!follow_up_ceiling_reached(
            facts.verification_follow_up_limit - 1,
            facts.verification_follow_up_limit
        ));
    }

    /// The builtin handlers resolve on the first poll; this reads them without a runtime
    /// because their future is a constant.
    fn builtin_decision<F>(future: F) -> HookDecision
    where
        F: Future<Output = Result<HookDecision, HookError>>,
    {
        let mut future = Box::pin(future);
        let waker = std::task::Waker::noop();
        let mut context = Context::from_waker(waker);
        match future.as_mut().poll(&mut context) {
            Poll::Ready(Ok(decision)) => decision,
            Poll::Ready(Err(error)) => panic!("a builtin guard cannot fail: {error:?}"),
            Poll::Pending => panic!("the builtin guard must answer on the first poll"),
        }
    }

    // -- cancellation inside the answer's own poll ------------------------

    /// A hook that cancels the turn inside the poll that produces its answer.
    ///
    /// `yield_now` is what makes this a race and not a pre-cancelled token: the first poll
    /// resolves nothing, so the cancellation and the decision share the poll that the
    /// registry is about to consume. This is the window `HookRegistry::run`'s post-attempt
    /// recheck exists to close — without it every answer below would be honoured against a
    /// turn that has already stopped.
    struct RacingHook {
        id: &'static str,
        cancel: CancelToken,
        answer: RaceAnswer,
    }

    #[derive(Clone, Copy, Debug)]
    enum RaceAnswer {
        Allow,
        Block,
        Error,
        IllegalRewrite,
        Panic,
    }

    impl LoopHook for RacingHook {
        fn id(&self) -> &str {
            self.id
        }

        fn points(&self) -> &'static [HookPoint] {
            TOOL_POINTS
        }

        fn handle<'a>(
            &'a self,
            _context: &'a HookContext,
            payload: &'a HookPayload,
        ) -> HookFuture<'a> {
            let cancel = self.cancel.clone();
            let answer = self.answer;
            // Built before the await: the payload is the chain's input, and the rewrite below
            // is deliberately one the legality rule would refuse (identity moved).
            let illegal = payload.calls.clone().map(|mut calls| {
                calls[0].call_index = 99;
                HookPayload {
                    calls: Some(calls),
                    ..HookPayload::default()
                }
            });
            Box::pin(async move {
                tokio::task::yield_now().await;
                cancel.cancel("user_cancelled", "2026-12-13T00:00:00.000Z");
                match answer {
                    RaceAnswer::Allow => Ok(HookDecision::Allow),
                    RaceAnswer::Block => Ok(HookDecision::Block {
                        reason: "stopped while answering".to_string(),
                    }),
                    RaceAnswer::Error => Err(HookError::new("boom")),
                    RaceAnswer::IllegalRewrite => {
                        Ok(HookDecision::Rewrite(illegal.expect("a call")))
                    }
                    RaceAnswer::Panic => panic!("a hook panicked in the poll that cancelled"),
                }
            })
        }
    }

    #[tokio::test]
    async fn a_cancel_in_the_answer_s_poll_outranks_the_answer() {
        for answer in [
            RaceAnswer::Allow,
            RaceAnswer::Block,
            RaceAnswer::Error,
            RaceAnswer::IllegalRewrite,
            RaceAnswer::Panic,
        ] {
            let registry = HookRegistry::new();
            let cancel = CancelToken::new();
            registry
                .register(
                    "session:s1",
                    Arc::new(RacingHook {
                        id: "races",
                        cancel: cancel.clone(),
                        answer,
                    }),
                )
                .expect("registration");
            let run = registry
                .run(
                    &context(HookPoint::Starting),
                    payload_with_call(),
                    &cancel,
                    None,
                )
                .await;
            assert_eq!(
                run.verdict,
                HookVerdict::Cancelled,
                "{answer:?}: the stop outranks the answer it caused"
            );
            assert!(
                run.failures.is_empty(),
                "{answer:?}: a cancelled turn is not a hook fault: {:?}",
                run.failures
            );
            assert!(
                !registry.is_paused("session:s1", "races"),
                "{answer:?}: a cancelled turn must not pause the hook either"
            );
        }
    }

    /// The same race with the hook's own timer pending: the cancellation and the `Allow` land
    /// in one poll, before the 1 ms deadline, and the stop must outrank the answer rather than
    /// letting the timer (or the answer) decide.
    #[tokio::test(start_paused = true)]
    async fn a_cancel_in_the_poll_outranks_a_pending_timeout() {
        struct CancelThenAllow {
            cancel: CancelToken,
        }

        impl LoopHook for CancelThenAllow {
            fn id(&self) -> &str {
                "cancel-then-allow"
            }

            fn policy(&self) -> HookPolicy {
                HookPolicy {
                    on_failure: OnFailure::Block,
                    timeout_ms: Some(1),
                    ..HookPolicy::default()
                }
            }

            fn points(&self) -> &'static [HookPoint] {
                TOOL_POINTS
            }

            fn handle<'a>(
                &'a self,
                _context: &'a HookContext,
                _payload: &'a HookPayload,
            ) -> HookFuture<'a> {
                let cancel = self.cancel.clone();
                Box::pin(async move {
                    tokio::task::yield_now().await;
                    cancel.cancel("user_cancelled", "2026-12-13T00:00:00.000Z");
                    Ok(HookDecision::Allow)
                })
            }
        }

        let registry = HookRegistry::new();
        let cancel = CancelToken::new();
        registry
            .register(
                "session:s1",
                Arc::new(CancelThenAllow {
                    cancel: cancel.clone(),
                }),
            )
            .expect("registration");
        let run = registry
            .run(
                &context(HookPoint::Starting),
                payload_with_call(),
                &cancel,
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Cancelled);
        assert!(run.failures.is_empty(), "{:?}", run.failures);
        assert!(!registry.is_paused("session:s1", "cancel-then-allow"));
    }

    const STEP_ONLY: &[HookPoint] = &[HookPoint::StepStarting];

    /// A handler that spends part of the paused clock before answering.
    struct SlowAnswer {
        id: &'static str,
        policy: HookPolicy,
        wait: Duration,
        decision: HookDecision,
        calls: Arc<AtomicUsize>,
    }

    impl LoopHook for SlowAnswer {
        fn id(&self) -> &str {
            self.id
        }

        fn policy(&self) -> HookPolicy {
            self.policy.clone()
        }

        fn points(&self) -> &'static [HookPoint] {
            STEP_ONLY
        }

        fn handle<'a>(
            &'a self,
            _context: &'a HookContext,
            _payload: &'a HookPayload,
        ) -> HookFuture<'a> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            let wait = self.wait;
            let decision = self.decision.clone();
            Box::pin(async move {
                tokio::time::sleep(wait).await;
                Ok(decision)
            })
        }
    }

    fn slow_answer(
        registry: &HookRegistry,
        id: &'static str,
        policy: HookPolicy,
        wait_ms: u64,
        decision: HookDecision,
    ) -> Arc<AtomicUsize> {
        let calls = Arc::new(AtomicUsize::new(0));
        registry
            .register(
                "session:s1",
                Arc::new(SlowAnswer {
                    id,
                    policy,
                    wait: Duration::from_millis(wait_ms),
                    decision,
                    calls: Arc::clone(&calls),
                }),
            )
            .expect("registration");
        calls
    }

    /// Two handlers each wanting 35 ms of the chain's 50 ms clock: the second is entered with
    /// the 15 ms the first left, so its 35 ms answer never lands and the chain ends with the
    /// budget's `OutOfTime` rather than the `Block` that handler would have spoken. The spent
    /// budget is not a hook fault and pauses nothing.
    #[tokio::test(start_paused = true)]
    async fn handlers_share_one_clock_so_a_late_answer_is_out_of_time() {
        let registry = HookRegistry::new();
        let first = slow_answer(
            &registry,
            "first",
            HookPolicy::default(),
            35,
            HookDecision::Allow,
        );
        let second = slow_answer(
            &registry,
            "second",
            HookPolicy::default(),
            35,
            HookDecision::Block {
                reason: "too late to matter".to_string(),
            },
        );

        let started = Instant::now();
        let run = registry
            .run(
                &context(HookPoint::StepStarting),
                HookPayload::default(),
                &CancelToken::new(),
                Some(Duration::from_millis(50)),
            )
            .await;

        assert_eq!(run.verdict, HookVerdict::OutOfTime);
        assert_eq!(
            started.elapsed(),
            Duration::from_millis(50),
            "the chain stops at its shared deadline, not at the second handler's own 35 ms"
        );
        assert_eq!(first.load(Ordering::SeqCst), 1);
        assert_eq!(
            second.load(Ordering::SeqCst),
            1,
            "the second handler is entered, but with only what the first left"
        );
        assert!(
            run.failures.is_empty(),
            "the budget is not a hook fault: {:?}",
            run.failures
        );
        assert!(
            !registry.is_paused("session:s1", "second"),
            "a spent budget pauses nothing"
        );
    }

    /// A clock with nothing left never enters the first handler: the chain stops before it.
    #[tokio::test(start_paused = true)]
    async fn a_spent_clock_never_enters_the_first_handler() {
        let registry = HookRegistry::new();
        let calls = slow_answer(
            &registry,
            "first",
            HookPolicy::default(),
            1,
            HookDecision::Allow,
        );

        let run = registry
            .run(
                &context(HookPoint::StepStarting),
                HookPayload::default(),
                &CancelToken::new(),
                Some(Duration::ZERO),
            )
            .await;

        assert_eq!(run.verdict, HookVerdict::OutOfTime);
        assert_eq!(calls.load(Ordering::SeqCst), 0);
        assert!(run.failures.is_empty(), "{:?}", run.failures);
        assert!(!registry.is_paused("session:s1", "first"));
    }

    /// The positive control for the pair above: the same two handlers with no turn clock both
    /// run their full 35 ms and the second's `Block` is adopted.
    #[tokio::test(start_paused = true)]
    async fn without_a_turn_clock_both_handlers_are_heard() {
        let registry = HookRegistry::new();
        let first = slow_answer(
            &registry,
            "first",
            HookPolicy::default(),
            35,
            HookDecision::Allow,
        );
        let second = slow_answer(
            &registry,
            "second",
            HookPolicy::default(),
            35,
            HookDecision::Block {
                reason: "too late to matter".to_string(),
            },
        );

        let started = Instant::now();
        let run = registry
            .run(
                &context(HookPoint::StepStarting),
                HookPayload::default(),
                &CancelToken::new(),
                None,
            )
            .await;

        assert_eq!(
            run.verdict,
            HookVerdict::Blocked {
                hook_id: "second".to_string(),
                reason: "too late to matter".to_string(),
            }
        );
        assert_eq!(started.elapsed(), Duration::from_millis(70));
        assert_eq!(first.load(Ordering::SeqCst), 1);
        assert_eq!(second.load(Ordering::SeqCst), 1);
        assert!(run.failures.is_empty(), "{:?}", run.failures);
    }

    // -- result points: `AfterExecute` and `Observe` ----------------------

    const RESULT_POINTS: &[HookPoint] = &[HookPoint::AfterExecute, HookPoint::Observe];
    const OBSERVE_ONLY: &[HookPoint] = &[HookPoint::Observe];

    fn sample_execution() -> ToolExecution {
        ToolExecution {
            outcome: Outcome::Succeeded,
            summary: "wrote asked.txt".to_string(),
            output: Some(b"body".to_vec()),
            output_digest: Some("exec-digest".to_string()),
            exit_code: None,
            error_class: None,
            truncated: false,
            execution_quiescent: true,
            side_effect_started: true,
            details: None,
        }
    }

    fn sample_result() -> ToolResultPayload {
        ToolResultPayload {
            operation_id: "op:1".to_string(),
            outcome: Outcome::Succeeded,
            pair_state: PairState::Paired,
            tool_name: None,
            target: None,
            output_ref: None,
            output_digest: Some("result-digest".to_string()),
            summary: Some("wrote asked.txt".to_string()),
            exit_code: None,
            error_class: None,
            truncated: None,
            execution_quiescent: Some(true),
            late_notice: None,
            media: None,
            artifacts: None,
            plan_revision: None,
        }
    }

    fn executed_view<'a>(execution: &'a ToolExecution) -> HookResultView<'a> {
        HookResultView::AfterExecute(AfterExecuteView {
            operation_id: "op:1",
            tool_name: "fs.write",
            execution,
        })
    }

    fn observed_view(result: &ToolResultPayload) -> HookResultView<'_> {
        HookResultView::Observe(ObserveView {
            result,
            state: OperationState::Committed,
        })
    }

    /// What a hook read off the view, copied out so the assertion can happen after the run.
    #[derive(Clone, Debug, PartialEq)]
    struct SeenResult {
        point: HookPoint,
        operation_id: String,
        tool_name: Option<String>,
        outcome: Outcome,
        summary: Option<String>,
        digest: Option<String>,
        state: Option<OperationState>,
    }

    /// A hook that reads the view and never sees the payload as a result carrier.
    struct ViewHook {
        id: &'static str,
        points: &'static [HookPoint],
        decision: HookDecision,
        seen: Arc<Mutex<Vec<SeenResult>>>,
    }

    impl LoopHook for ViewHook {
        fn id(&self) -> &str {
            self.id
        }

        fn points(&self) -> &'static [HookPoint] {
            self.points
        }

        fn handle<'a>(
            &'a self,
            _context: &'a HookContext,
            _payload: &'a HookPayload,
        ) -> HookFuture<'a> {
            panic!(
                "{} is a result point: the registry must serve it through `handle_result`",
                self.id
            )
        }

        fn handle_result<'a>(
            &'a self,
            _context: &'a HookContext,
            _payload: &'a HookPayload,
            view: &'a HookResultView<'a>,
        ) -> HookFuture<'a> {
            let seen = match view {
                HookResultView::AfterExecute(view) => SeenResult {
                    point: HookPoint::AfterExecute,
                    operation_id: view.operation_id.to_string(),
                    tool_name: Some(view.tool_name.to_string()),
                    outcome: view.execution.outcome,
                    summary: Some(view.execution.summary.clone()),
                    digest: view.execution.output_digest.clone(),
                    state: None,
                },
                HookResultView::Observe(view) => SeenResult {
                    point: HookPoint::Observe,
                    operation_id: view.result.operation_id.clone(),
                    tool_name: None,
                    outcome: view.result.outcome,
                    summary: view.result.summary.clone(),
                    digest: view.result.output_digest.clone(),
                    state: Some(view.state),
                },
            };
            self.seen.lock().expect("seen").push(seen);
            let decision = self.decision.clone();
            Box::pin(async move { Ok(decision) })
        }
    }

    fn view_hook(
        id: &'static str,
        points: &'static [HookPoint],
        decision: HookDecision,
    ) -> (Arc<dyn LoopHook>, Arc<Mutex<Vec<SeenResult>>>) {
        let seen = Arc::new(Mutex::new(Vec::new()));
        let hook: Arc<dyn LoopHook> = Arc::new(ViewHook {
            id,
            points,
            decision,
            seen: Arc::clone(&seen),
        });
        (hook, seen)
    }

    /// The view is the call's own facts, borrowed: the operation and the tool's name, the
    /// execution `Tool::execute` returned, or the committed result payload with the state
    /// the same commit projected. The writable payload is not the result and stays empty.
    #[tokio::test]
    async fn a_result_point_hands_its_facts_over_read_only() {
        assert_eq!(
            executed_view(&sample_execution()).point(),
            HookPoint::AfterExecute
        );
        assert_eq!(observed_view(&sample_result()).point(), HookPoint::Observe);

        let execution = sample_execution();
        let result = sample_result();

        let registry = HookRegistry::new();
        let (hook, seen) = view_hook("reader", RESULT_POINTS, HookDecision::Observe);
        registry.register("session:s1", hook).expect("registration");

        let run = registry
            .run_result(
                &context(HookPoint::AfterExecute),
                &executed_view(&execution),
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Continue);
        assert!(run.failures.is_empty(), "{:?}", run.failures);
        assert_eq!(
            run.payload,
            HookPayload::default(),
            "a result point's payload starts empty and the result is not a rewrite target"
        );

        let run = registry
            .run_result(
                &context(HookPoint::Observe),
                &observed_view(&result),
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Continue);
        assert!(run.failures.is_empty(), "{:?}", run.failures);

        let seen = seen.lock().expect("seen").clone();
        assert_eq!(seen.len(), 2);
        assert_eq!(
            seen[0],
            SeenResult {
                point: HookPoint::AfterExecute,
                operation_id: "op:1".to_string(),
                tool_name: Some("fs.write".to_string()),
                outcome: Outcome::Succeeded,
                summary: Some("wrote asked.txt".to_string()),
                digest: Some("exec-digest".to_string()),
                state: None,
            }
        );
        assert_eq!(
            seen[1],
            SeenResult {
                point: HookPoint::Observe,
                operation_id: "op:1".to_string(),
                tool_name: None,
                outcome: Outcome::Succeeded,
                summary: Some("wrote asked.txt".to_string()),
                digest: Some("result-digest".to_string()),
                state: Some(OperationState::Committed),
            }
        );

        // The empty-registry question the call sites ask before building a view.
        assert!(registry.is_empty_for("session:s2", HookPoint::Observe));
        let empty = HookRegistry::new();
        let run = empty
            .run_result(
                &context(HookPoint::Observe),
                &observed_view(&result),
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Continue);
        assert_eq!(run.payload, HookPayload::default());
        assert!(run.failures.is_empty());
    }

    /// A hook written before result points existed implements `handle` only. The default
    /// `handle_result` forwards to it, so it still runs — with the empty payload a result
    /// point starts from — and can still state a directive.
    #[tokio::test]
    async fn a_hook_without_handle_result_keeps_working_at_a_result_point() {
        let execution = sample_execution();
        let observed: Arc<Mutex<Vec<HookPayload>>> = Arc::new(Mutex::new(Vec::new()));
        let recorder = Arc::clone(&observed);
        let (legacy, calls) = FnHook::build(
            "legacy",
            HookPolicy::default(),
            RESULT_POINTS,
            move |_context, payload| {
                recorder.lock().expect("observed").push(payload.clone());
                HookDecision::Rewrite(HookPayload {
                    directive: Some("seen it".to_string()),
                    ..HookPayload::default()
                })
            },
        );
        let registry = HookRegistry::new();
        registry
            .register("session:s1", legacy)
            .expect("registration");

        let run = registry
            .run_result(
                &context(HookPoint::AfterExecute),
                &executed_view(&execution),
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Continue);
        assert!(run.failures.is_empty(), "{:?}", run.failures);
        assert_eq!(calls.load(Ordering::SeqCst), 1);
        assert_eq!(
            *observed.lock().expect("observed"),
            vec![HookPayload::default()],
            "the legacy handler reads the empty payload, as it would at any new point"
        );
        assert_eq!(run.payload.directive.as_deref(), Some("seen it"));
    }

    /// Calls and text are the view's facts, so a rewrite that states either is refused
    /// whole: the directive beside it does not travel, and the next hook reads the payload
    /// as it was. Under `Block` the point stops before that hook runs at all.
    #[tokio::test]
    async fn a_result_rewrite_may_state_a_directive_and_nothing_else() {
        for point in RESULT_POINTS {
            for (case, rewrite, message) in [
                (
                    "calls",
                    HookPayload {
                        calls: payload_with_call().calls,
                        directive: Some("smuggled".to_string()),
                        ..HookPayload::default()
                    },
                    "read-only",
                ),
                (
                    "text",
                    HookPayload {
                        text: Some("smuggled".to_string()),
                        directive: Some("smuggled".to_string()),
                        ..HookPayload::default()
                    },
                    "no text",
                ),
            ] {
                for on_failure in [OnFailure::Pause, OnFailure::Block] {
                    let rewrite = rewrite.clone();
                    let registry = HookRegistry::new();
                    let (smuggler, _) = FnHook::build(
                        "smuggler",
                        HookPolicy {
                            on_failure,
                            ..HookPolicy::default()
                        },
                        RESULT_POINTS,
                        move |_context, _payload| HookDecision::Rewrite(rewrite.clone()),
                    );
                    let after_seen: Arc<Mutex<Vec<HookPayload>>> = Arc::new(Mutex::new(Vec::new()));
                    let recorder = Arc::clone(&after_seen);
                    let (after, after_calls) = FnHook::build(
                        "after",
                        HookPolicy {
                            order: 1,
                            ..HookPolicy::default()
                        },
                        RESULT_POINTS,
                        move |_context, payload| {
                            recorder.lock().expect("after").push(payload.clone());
                            HookDecision::Allow
                        },
                    );
                    registry
                        .register("session:s1", smuggler)
                        .expect("registration");
                    registry
                        .register("session:s1", after)
                        .expect("registration");

                    let execution = sample_execution();
                    let result = sample_result();
                    let run = match point {
                        HookPoint::AfterExecute => {
                            registry
                                .run_result(
                                    &context(*point),
                                    &executed_view(&execution),
                                    &CancelToken::new(),
                                    None,
                                )
                                .await
                        }
                        _ => {
                            registry
                                .run_result(
                                    &context(*point),
                                    &observed_view(&result),
                                    &CancelToken::new(),
                                    None,
                                )
                                .await
                        }
                    };

                    assert_eq!(run.failures.len(), 1, "{point:?}/{case}/{on_failure:?}");
                    assert_eq!(
                        run.failures[0].fault.as_str(),
                        "invalid_rewrite",
                        "{point:?}/{case}/{on_failure:?}"
                    );
                    let stated = run.failures[0].fault.message().expect("a message");
                    assert!(stated.contains(message), "{point:?}/{case}: {stated}");
                    assert!(
                        stated.contains(point.as_str()),
                        "{point:?}/{case}: the message names the point: {stated}"
                    );

                    let after_seen = after_seen.lock().expect("after");
                    match on_failure {
                        OnFailure::Pause => {
                            assert_eq!(run.verdict, HookVerdict::Continue);
                            assert_eq!(run.payload, HookPayload::default());
                            assert_eq!(
                                *after_seen,
                                vec![HookPayload::default()],
                                "{point:?}/{case}: nothing of the refused patch survives"
                            );
                        }
                        OnFailure::Block => {
                            assert!(
                                matches!(run.verdict, HookVerdict::Blocked { .. }),
                                "{point:?}/{case}: {run:?}"
                            );
                            assert_eq!(after_calls.load(Ordering::SeqCst), 0);
                            assert!(after_seen.is_empty());
                        }
                    }
                }
            }
        }
    }

    /// An explicit `Block` at a result point is a policy statement about the work that would
    /// follow, not a fault: the chain stops, nothing is paused, and the execution's own
    /// facts are untouched.
    #[tokio::test]
    async fn an_explicit_block_at_a_result_point_stops_the_chain() {
        let registry = HookRegistry::new();
        let (blocking, _) = FnHook::build(
            "stop-future-work",
            HookPolicy::default(),
            OBSERVE_ONLY,
            |_context, _payload| HookDecision::Block {
                reason: "no further work after this call".to_string(),
            },
        );
        let (after, after_calls) = FnHook::build(
            "after",
            HookPolicy {
                order: 1,
                ..HookPolicy::default()
            },
            OBSERVE_ONLY,
            |_context, _payload| HookDecision::Allow,
        );
        registry
            .register("session:s1", blocking)
            .expect("registration");
        registry
            .register("session:s1", after)
            .expect("registration");

        let result = sample_result();
        let run = registry
            .run_result(
                &context(HookPoint::Observe),
                &observed_view(&result),
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(
            run.verdict,
            HookVerdict::Blocked {
                hook_id: "stop-future-work".to_string(),
                reason: "no further work after this call".to_string(),
            }
        );
        assert!(
            run.failures.is_empty(),
            "a block is a policy statement, not a fault: {:?}",
            run.failures
        );
        assert_eq!(after_calls.load(Ordering::SeqCst), 0);
        assert!(!registry.is_paused("session:s1", "stop-future-work"));
    }

    /// Cancellation outranks a result hook, including one that cancels inside the poll that
    /// answers: the answer, its directive and its fault must not survive the stop.
    #[tokio::test]
    async fn a_cancel_in_a_result_answer_s_poll_outranks_it() {
        struct CancelThenRewrite {
            cancel: CancelToken,
            calls: Arc<AtomicUsize>,
        }

        impl LoopHook for CancelThenRewrite {
            fn id(&self) -> &str {
                "cancel-then-rewrite"
            }

            fn points(&self) -> &'static [HookPoint] {
                RESULT_POINTS
            }

            fn handle<'a>(
                &'a self,
                _context: &'a HookContext,
                _payload: &'a HookPayload,
            ) -> HookFuture<'a> {
                panic!("a result point is served by `handle_result`");
            }

            fn handle_result<'a>(
                &'a self,
                _context: &'a HookContext,
                _payload: &'a HookPayload,
                _view: &'a HookResultView<'a>,
            ) -> HookFuture<'a> {
                self.calls.fetch_add(1, Ordering::SeqCst);
                let cancel = self.cancel.clone();
                Box::pin(async move {
                    tokio::task::yield_now().await;
                    cancel.cancel("user_cancelled", "2026-12-14T00:00:00.000Z");
                    Ok(HookDecision::Rewrite(HookPayload {
                        directive: Some("too late".to_string()),
                        ..HookPayload::default()
                    }))
                })
            }
        }

        let registry = HookRegistry::new();
        let cancel = CancelToken::new();
        let calls = Arc::new(AtomicUsize::new(0));
        registry
            .register(
                "session:s1",
                Arc::new(CancelThenRewrite {
                    cancel: cancel.clone(),
                    calls: Arc::clone(&calls),
                }),
            )
            .expect("registration");

        let result = sample_result();
        let run = registry
            .run_result(
                &context(HookPoint::Observe),
                &observed_view(&result),
                &cancel,
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Cancelled);
        assert!(run.failures.is_empty(), "{:?}", run.failures);
        assert_eq!(run.payload, HookPayload::default());
        assert_eq!(calls.load(Ordering::SeqCst), 1);
        assert!(!registry.is_paused("session:s1", "cancel-then-rewrite"));

        // A token already cancelled never enters the handler at all.
        let registry = HookRegistry::new();
        let (hook, entered) = FnHook::build(
            "never",
            HookPolicy {
                on_failure: OnFailure::Block,
                ..HookPolicy::default()
            },
            RESULT_POINTS,
            |_context, _payload| HookDecision::Block {
                reason: "never runs".to_string(),
            },
        );
        registry.register("session:s1", hook).expect("registration");
        let cancelled = CancelToken::new();
        assert!(cancelled.cancel("user_cancelled", "2026-12-14T00:00:00.000Z"));
        let run = registry
            .run_result(
                &context(HookPoint::AfterExecute),
                &executed_view(&sample_execution()),
                &cancelled,
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Cancelled);
        assert!(run.failures.is_empty());
        assert_eq!(entered.load(Ordering::SeqCst), 0);
    }

    /// A handler that spends part of the paused clock at a result point.
    struct SlowResultAnswer {
        id: &'static str,
        wait: Duration,
        decision: HookDecision,
        calls: Arc<AtomicUsize>,
    }

    impl LoopHook for SlowResultAnswer {
        fn id(&self) -> &str {
            self.id
        }

        fn points(&self) -> &'static [HookPoint] {
            OBSERVE_ONLY
        }

        fn handle<'a>(
            &'a self,
            _context: &'a HookContext,
            _payload: &'a HookPayload,
        ) -> HookFuture<'a> {
            panic!("a result point is served by `handle_result`");
        }

        fn handle_result<'a>(
            &'a self,
            _context: &'a HookContext,
            _payload: &'a HookPayload,
            _view: &'a HookResultView<'a>,
        ) -> HookFuture<'a> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            let wait = self.wait;
            let decision = self.decision.clone();
            Box::pin(async move {
                tokio::time::sleep(wait).await;
                Ok(decision)
            })
        }
    }

    /// The result chain is the same chain: one absolute deadline, so two handlers each
    /// wanting 35 ms of a 50 ms clock leave the second's answer no time to be adopted. A
    /// spent budget is not a hook fault and pauses nothing.
    #[tokio::test(start_paused = true)]
    async fn a_result_chain_spends_one_shared_clock() {
        let registry = HookRegistry::new();
        let mut calls = Vec::new();
        for (id, decision) in [
            ("first", HookDecision::Allow),
            (
                "second",
                HookDecision::Block {
                    reason: "too late to matter".to_string(),
                },
            ),
        ] {
            let seen = Arc::new(AtomicUsize::new(0));
            registry
                .register(
                    "session:s1",
                    Arc::new(SlowResultAnswer {
                        id,
                        wait: Duration::from_millis(35),
                        decision,
                        calls: Arc::clone(&seen),
                    }),
                )
                .expect("registration");
            calls.push(seen);
        }

        let result = sample_result();
        let started = Instant::now();
        let run = registry
            .run_result(
                &context(HookPoint::Observe),
                &observed_view(&result),
                &CancelToken::new(),
                Some(Duration::from_millis(50)),
            )
            .await;

        assert_eq!(run.verdict, HookVerdict::OutOfTime);
        assert_eq!(
            started.elapsed(),
            Duration::from_millis(50),
            "the chain stops at its shared deadline"
        );
        assert_eq!(calls[0].load(Ordering::SeqCst), 1);
        assert_eq!(
            calls[1].load(Ordering::SeqCst),
            1,
            "the second handler is entered with only what the first left"
        );
        assert!(run.failures.is_empty(), "{:?}", run.failures);
        assert!(
            !registry.is_paused("session:s1", "second"),
            "a spent budget pauses nothing"
        );
    }

    // -- subscription snapshots -------------------------------------------
    //
    // A result point reports after its dispatch group closed, so the group answers "who do I
    // tell" once, at its start, and the tests below change the registry *between* that answer
    // and the delivery. A registration made in that window belongs to the next group; a
    // removal or a pause takes effect immediately.

    /// A group that began with nobody registered tells nobody. The handler that arrived
    /// during the group is live at every other question the registry answers — it is just not
    /// one of this group's subscribers, so it is not handed the result and cannot block on it.
    #[tokio::test]
    async fn a_group_that_began_empty_does_not_acquire_a_subscriber() {
        let registry = HookRegistry::new();
        let snapshot = registry.subscriptions("session:s1", HookPoint::AfterExecute);
        assert!(
            !snapshot.wants_result(),
            "a group with nobody to tell keeps no payload"
        );

        let (late, calls) = FnHook::build(
            "late",
            HookPolicy::default(),
            RESULT_POINTS,
            |_context, _payload| HookDecision::Block {
                reason: "a result I had no say in".to_string(),
            },
        );
        registry.register("session:s1", late).expect("registration");
        assert_eq!(
            registry.active_hooks("session:s1", HookPoint::AfterExecute),
            vec!["late"],
            "the registration itself is live; the snapshot is what keeps it out"
        );

        let execution = sample_execution();
        let run = registry
            .run_result_scoped(
                &snapshot,
                &context(HookPoint::AfterExecute),
                &executed_view(&execution),
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(
            run.verdict,
            HookVerdict::Continue,
            "a handler registered after the group began cannot block its result"
        );
        assert!(run.failures.is_empty(), "{:?}", run.failures);
        assert_eq!(calls.load(Ordering::SeqCst), 0);

        // The next group is a new question, and the handler is part of the answer.
        let next = registry.subscriptions("session:s1", HookPoint::AfterExecute);
        assert!(next.wants_result());
        let run = registry
            .run_result_scoped(
                &next,
                &context(HookPoint::AfterExecute),
                &executed_view(&execution),
                &CancelToken::new(),
                None,
            )
            .await;
        assert!(matches!(run.verdict, HookVerdict::Blocked { .. }));
        assert_eq!(calls.load(Ordering::SeqCst), 1);
    }

    /// One subscriber at the start is still the whole group: a second handler registered
    /// during it is not added to the delivery, and the chain that runs is the one that was
    /// announced.
    #[tokio::test]
    async fn a_group_tells_the_subscribers_it_started_with() {
        let registry = HookRegistry::new();
        let (early, early_calls) = FnHook::build(
            "early",
            HookPolicy::default(),
            RESULT_POINTS,
            |_context, _payload| HookDecision::Allow,
        );
        registry
            .register("session:s1", early)
            .expect("registration");
        let snapshot = registry.subscriptions("session:s1", HookPoint::AfterExecute);
        assert!(snapshot.wants_result());

        let (late, late_calls) = FnHook::build(
            "late",
            HookPolicy::default(),
            RESULT_POINTS,
            |_context, _payload| HookDecision::Block {
                reason: "arrived too late".to_string(),
            },
        );
        registry.register("session:s1", late).expect("registration");
        assert_eq!(
            registry.active_hooks("session:s1", HookPoint::AfterExecute),
            vec!["early", "late"]
        );

        let execution = sample_execution();
        let run = registry
            .run_result_scoped(
                &snapshot,
                &context(HookPoint::AfterExecute),
                &executed_view(&execution),
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Continue);
        assert!(run.failures.is_empty(), "{:?}", run.failures);
        assert_eq!(early_calls.load(Ordering::SeqCst), 1);
        assert_eq!(late_calls.load(Ordering::SeqCst), 0);
    }

    /// Dropping an id and registering it again is two registrations, not one that moved: the
    /// old `seq` is gone from the registry, so it cannot run, and the new one was allocated
    /// after the group began, so it is outside the group too.
    #[tokio::test]
    async fn a_re_registered_id_is_outside_the_group_it_replaced() {
        let registry = HookRegistry::new();
        let (original, original_calls) = FnHook::build(
            "again",
            HookPolicy::default(),
            RESULT_POINTS,
            |_context, _payload| HookDecision::Block {
                reason: "the original".to_string(),
            },
        );
        registry
            .register("session:s1", original)
            .expect("registration");
        let snapshot = registry.subscriptions("session:s1", HookPoint::AfterExecute);
        assert!(snapshot.wants_result());

        assert!(registry.unregister("session:s1", "again"));
        let (replacement, replacement_calls) = FnHook::build(
            "again",
            HookPolicy::default(),
            RESULT_POINTS,
            |_context, _payload| HookDecision::Block {
                reason: "the replacement".to_string(),
            },
        );
        registry
            .register("session:s1", replacement)
            .expect("registration");
        assert_eq!(
            registry.active_hooks("session:s1", HookPoint::AfterExecute),
            vec!["again"],
            "the id is registered again for the next group"
        );

        let execution = sample_execution();
        let run = registry
            .run_result_scoped(
                &snapshot,
                &context(HookPoint::AfterExecute),
                &executed_view(&execution),
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(
            run.verdict,
            HookVerdict::Continue,
            "neither the removed registration nor its replacement answers this group"
        );
        assert!(run.failures.is_empty(), "{:?}", run.failures);
        assert_eq!(original_calls.load(Ordering::SeqCst), 0);
        assert_eq!(replacement_calls.load(Ordering::SeqCst), 0);

        let next = registry.subscriptions("session:s1", HookPoint::AfterExecute);
        let run = registry
            .run_result_scoped(
                &next,
                &context(HookPoint::AfterExecute),
                &executed_view(&execution),
                &CancelToken::new(),
                None,
            )
            .await;
        assert!(matches!(run.verdict, HookVerdict::Blocked { .. }));
        assert_eq!(original_calls.load(Ordering::SeqCst), 0);
        assert_eq!(replacement_calls.load(Ordering::SeqCst), 1);
    }

    /// A pause and an unregister both land between the snapshot and the delivery, and both are
    /// read from the registry then: the paused handler is not entered again, the removed one is
    /// not entered at all.
    #[tokio::test]
    async fn a_pause_and_an_unregister_land_before_delivery() {
        struct Faults {
            calls: Arc<AtomicUsize>,
        }

        impl LoopHook for Faults {
            fn id(&self) -> &str {
                "faults"
            }

            fn policy(&self) -> HookPolicy {
                HookPolicy {
                    on_failure: OnFailure::Pause,
                    ..HookPolicy::default()
                }
            }

            fn points(&self) -> &'static [HookPoint] {
                RESULT_POINTS
            }

            fn handle<'a>(
                &'a self,
                _context: &'a HookContext,
                _payload: &'a HookPayload,
            ) -> HookFuture<'a> {
                panic!("a result point is served by `handle_result`");
            }

            fn handle_result<'a>(
                &'a self,
                _context: &'a HookContext,
                _payload: &'a HookPayload,
                _view: &'a HookResultView<'a>,
            ) -> HookFuture<'a> {
                self.calls.fetch_add(1, Ordering::SeqCst);
                Box::pin(async { Err(HookError::new("boom")) })
            }
        }

        let registry = HookRegistry::new();
        let faults_calls = Arc::new(AtomicUsize::new(0));
        registry
            .register(
                "session:s1",
                Arc::new(Faults {
                    calls: Arc::clone(&faults_calls),
                }),
            )
            .expect("registration");
        let (leaving, leaving_calls) = FnHook::build(
            "leaving",
            HookPolicy::default(),
            RESULT_POINTS,
            |_context, _payload| HookDecision::Allow,
        );
        registry
            .register("session:s1", leaving)
            .expect("registration");

        let snapshot = registry.subscriptions("session:s1", HookPoint::AfterExecute);
        assert!(snapshot.wants_result());

        // An earlier group's delivery pauses "faults": `Pause` absorbs the error and carries on.
        let execution = sample_execution();
        let earlier = registry
            .run_result(
                &context(HookPoint::AfterExecute),
                &executed_view(&execution),
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(earlier.verdict, HookVerdict::Continue);
        assert_eq!(earlier.failures.len(), 1);
        assert!(registry.is_paused("session:s1", "faults"));
        assert_eq!(faults_calls.load(Ordering::SeqCst), 1);
        assert_eq!(leaving_calls.load(Ordering::SeqCst), 1);

        assert!(registry.unregister("session:s1", "leaving"));

        let run = registry
            .run_result_scoped(
                &snapshot,
                &context(HookPoint::AfterExecute),
                &executed_view(&execution),
                &CancelToken::new(),
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Continue);
        assert!(
            run.failures.is_empty(),
            "a paused registration is not entered again: {:?}",
            run.failures
        );
        assert_eq!(faults_calls.load(Ordering::SeqCst), 1);
        assert_eq!(
            leaving_calls.load(Ordering::SeqCst),
            1,
            "a handler unregistered before delivery is not entered"
        );
    }

    /// A snapshot answers one session at one point. A handler that declares another point, a
    /// disabled one and another session are all "nobody to tell", so the group keeps no
    /// payload for them.
    #[tokio::test]
    async fn a_snapshot_answers_one_session_at_one_point() {
        let registry = HookRegistry::new();
        let (observe_only, _) = view_hook("observe-only", OBSERVE_ONLY, HookDecision::Allow);
        registry
            .register("session:s1", observe_only)
            .expect("registration");
        let (disabled, _) = FnHook::build(
            "disabled",
            HookPolicy {
                enabled: false,
                ..HookPolicy::default()
            },
            RESULT_POINTS,
            |_context, _payload| HookDecision::Allow,
        );
        registry
            .register("session:s1", disabled)
            .expect("registration");

        assert!(
            !registry
                .subscriptions("session:s1", HookPoint::AfterExecute)
                .wants_result(),
            "an `Observe` handler is not an `AfterExecute` subscriber, and a disabled one is nobody"
        );
        assert!(registry
            .subscriptions("session:s1", HookPoint::Observe)
            .wants_result());
        assert!(
            !registry
                .subscriptions("session:s2", HookPoint::Observe)
                .wants_result(),
            "sessions stay isolated"
        );
        assert_eq!(
            registry
                .subscriptions("session:s1", HookPoint::Observe)
                .point(),
            HookPoint::Observe
        );
        assert_eq!(
            registry
                .subscriptions("session:s1", HookPoint::Observe)
                .session_id(),
            "session:s1"
        );
    }

    /// A snapshot answers one question, so handing it to another is a programming error and a
    /// debug build says so. (A release build still cannot reach a registration made after the
    /// snapshot; it just delivers to this session's chain at the point asked for.)
    #[tokio::test]
    #[should_panic(expected = "one session at one point")]
    async fn a_snapshot_from_another_point_is_refused() {
        let registry = HookRegistry::new();
        let snapshot = registry.subscriptions("session:s1", HookPoint::Observe);
        let execution = sample_execution();
        let _ = registry
            .run_result_scoped(
                &snapshot,
                &context(HookPoint::AfterExecute),
                &executed_view(&execution),
                &CancelToken::new(),
                None,
            )
            .await;
    }

    /// The scoped entry keeps the whole chain contract: cancellation outranks a handler that
    /// was admitted, and a spent clock is still one shared deadline.
    #[tokio::test]
    async fn a_cancelled_group_tells_nobody() {
        let registry = HookRegistry::new();
        let (hook, entered) = FnHook::build(
            "would-block",
            HookPolicy::default(),
            RESULT_POINTS,
            |_context, _payload| HookDecision::Block {
                reason: "never runs".to_string(),
            },
        );
        registry.register("session:s1", hook).expect("registration");
        let snapshot = registry.subscriptions("session:s1", HookPoint::AfterExecute);
        assert!(snapshot.wants_result());

        let cancelled = CancelToken::new();
        assert!(cancelled.cancel("user_cancelled", "2026-12-14T00:00:00.000Z"));
        let execution = sample_execution();
        let run = registry
            .run_result_scoped(
                &snapshot,
                &context(HookPoint::AfterExecute),
                &executed_view(&execution),
                &cancelled,
                None,
            )
            .await;
        assert_eq!(run.verdict, HookVerdict::Cancelled);
        assert!(run.failures.is_empty(), "{:?}", run.failures);
        assert_eq!(entered.load(Ordering::SeqCst), 0);
    }

    #[tokio::test(start_paused = true)]
    async fn a_scoped_result_chain_spends_one_shared_clock() {
        let registry = HookRegistry::new();
        let mut calls = Vec::new();
        for (id, decision) in [
            ("first", HookDecision::Allow),
            (
                "second",
                HookDecision::Block {
                    reason: "too late to matter".to_string(),
                },
            ),
        ] {
            let seen = Arc::new(AtomicUsize::new(0));
            registry
                .register(
                    "session:s1",
                    Arc::new(SlowResultAnswer {
                        id,
                        wait: Duration::from_millis(35),
                        decision,
                        calls: Arc::clone(&seen),
                    }),
                )
                .expect("registration");
            calls.push(seen);
        }
        let snapshot = registry.subscriptions("session:s1", HookPoint::Observe);
        assert!(snapshot.wants_result());

        let result = sample_result();
        let started = Instant::now();
        let run = registry
            .run_result_scoped(
                &snapshot,
                &context(HookPoint::Observe),
                &observed_view(&result),
                &CancelToken::new(),
                Some(Duration::from_millis(50)),
            )
            .await;

        assert_eq!(run.verdict, HookVerdict::OutOfTime);
        assert_eq!(
            started.elapsed(),
            Duration::from_millis(50),
            "the chain stops at its shared deadline"
        );
        assert_eq!(calls[0].load(Ordering::SeqCst), 1);
        assert_eq!(
            calls[1].load(Ordering::SeqCst),
            1,
            "the second handler is entered with only what the first left"
        );
        assert!(run.failures.is_empty(), "{:?}", run.failures);
    }
}
