//! `task.spawn` / `task.list` / `task.read` / `task.cancel` and siblings: the model-visible
//! contract of D6, plus parent guidance (`task.send`) and child responses (`task.respond`).
//!
//! The tools are thin on purpose. They parse the model's call, hand it to a
//! [`TaskControl`] — which this crate cannot implement, because the lifecycle lives in
//! `pet-harness` — and render the answer. What they must not do is decide anything: how many
//! children may run, whether the budget covers one, whether the parent's scope allows a path, or
//! whether a child may spawn. Every one of those decisions is the service's, and a tool that made
//! them would be a second policy.
//!
//! Three design points worth stating in the file rather than only in the report:
//!
//! * **`task.spawn` asks for no approval.** The spawn itself touches no user file: a `read_only`
//!   child cannot write, and an `isolated_write` child writes into its own snapshot. Every real
//!   effect a child makes is a *turn* tool call, which meets the permission gate on its own, with
//!   the parent's execution tier. Asking twice for one action is what makes people switch prompts
//!   off — and the merge back into the user's tree is the parent's own gated write.
//! * **`task.read` returns references.** The child's transcript stays in the child's session; the
//!   parent pays for a bounded summary plus `resultRef`/`artifactRefs`.
//! * **The answer always names the numbers.** Granted requests, the pool that is left and the
//!   reason a spawn was refused are in the answer, because "the model cannot spawn more" is only
//!   useful if the model can read why.

use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::event::{EffectClass, Outcome, RiskLevel, TargetKind, VersionState};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, PreparedCall, RecheckOutcome, TargetObservation, Tool,
    ToolContext, ToolDescriptor, ToolError, ToolExecution,
};
use pet_kernel::{CancelToken, ErrorClass};

use crate::{build_prepared, operation_id};

pub const SPAWN_TOOL: &str = "task.spawn";
pub const LIST_TOOL: &str = "task.list";
pub const READ_TOOL: &str = "task.read";
pub const CANCEL_TOOL: &str = "task.cancel";
/// F3 Task 2: continue a child that already reached a terminal state, on **its own** identity.
pub const RESUME_TOOL: &str = "task.resume";
/// Parent -> running child work guidance, visible at the child's next safe model boundary.
pub const SEND_TOOL: &str = "task.send";
/// Child -> parent structured finding / blocker / progress message.
pub const RESPOND_TOOL: &str = "task.respond";

pub const SPAWN_VERSION: &str = "task.spawn/1";
pub const LIST_VERSION: &str = "task.list/1";
pub const READ_VERSION: &str = "task.read/1";
pub const CANCEL_VERSION: &str = "task.cancel/1";
pub const RESUME_VERSION: &str = "task.resume/1";
pub const SEND_VERSION: &str = "task.send/1";
pub const RESPOND_VERSION: &str = "task.respond/1";

const MAX_INSTRUCTION_CHARS: usize = 4_000;
const MAX_GUIDANCE_CHARS: usize = 8_000;
const MAX_RESPONSE_MESSAGE_CHARS: usize = 20_000;
const MAX_RESPONSE_SUMMARY_CHARS: usize = 200;
/// A batch is a **split of one job** across roles: fewer than two **children** is a single
/// spawn, and more than four is a plan, not a batch (§Global Constraints: 2–4).
///
/// It is the count **after** `shards` is expanded, not the number of items written: "one
/// template, three copies" is a batch of three, and it is the spelling a model reaches for
/// first when the same job has to be split three ways.
const MIN_BATCH_ITEMS: usize = 2;
const MAX_BATCH_ITEMS: usize = 4;
/// `tasks[i].shards`: how many copies of **this** item to run. One copy is the item itself (so
/// the field is left out rather than set to 1), and four is what one call may ask for — the
/// expanded total is still bounded by [`MAX_BATCH_ITEMS`].
const MIN_SHARDS: usize = 2;
const MAX_SHARDS: usize = 4;
const MAX_ALLOWED_PATHS: usize = 16;
const ANSWER_BYTES: u64 = pet_kernel::tool_delivery::TOOL_PAGE_PAYLOAD_CONSERVATIVE_BYTES as u64;

/// The `task.spawn` call after parsing — everything the service needs, and nothing it has to
/// re-read from JSON.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TaskSpawnCall {
    pub parent_turn_id: String,
    pub parent_session_id: String,
    pub workspace_root: String,
    pub task: String,
    pub workspace_mode: String,
    pub allowed_paths: Vec<String>,
    pub model_requests: u64,
    /// `budget.wallClockMs`: a total wall clock the caller states. `None` = none stated, so the
    /// child runs while it makes progress instead of inheriting a default total.
    pub wall_clock_ms: Option<u64>,
    /// `budget.toolSeconds`: a cumulative tool allowance the caller states. `None` = no total;
    /// one tool call is bounded by no progress instead.
    pub tool_seconds: Option<u64>,
    /// `deadlineMs`: the host's cap, tighter than the ask when both are given.
    pub deadline_ms: Option<u64>,
    /// Legacy `roleId`: a fish-school role hint accepted for compatibility. `None` is the
    /// normal automatic contract — with the school on the harness assigns the built-in role
    /// from the job and `workspace_mode`; with it off the plain spawn keeps the old behaviour.
    pub role_id: Option<String>,
    /// `detach`: the parent's **normal** end does not wait for this child and does not cancel
    /// it (F3B Task C1). Only a fish-school spawn may detach — the user opening the school is
    /// what authorizes background work, and the service refuses the flag while it is off. It
    /// never weakens the rest: the child still holds a slot, still spends the shared pool, and
    /// a user Stop still stops it.
    pub detach: bool,
}

impl TaskSpawnCall {
    /// The two workspace modes this build understands, as the strings the service parses.
    pub fn workspace_mode_is_write(&self) -> bool {
        self.workspace_mode == "isolated_write"
    }
}

/// The brief a **batch** writes once and every child shares (F3 Task 1).
///
/// Why it exists at all: a batch is one job split across children, so the goal, the constraints
/// and what counts as done are the *same sentence* for all of them. Repeating it in each item
/// is how the copies drift — one child would be told an older acceptance than its sibling.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct SharedBrief {
    pub goal: String,
    pub constraints: Vec<String>,
    pub acceptance: Vec<String>,
}

impl SharedBrief {
    /// No goal, no constraints, no acceptance: that is not a brief, it is a missing one.
    pub fn is_empty(&self) -> bool {
        self.goal.trim().is_empty() && self.constraints.is_empty() && self.acceptance.is_empty()
    }
}

/// One job inside a batch: the single-spawn call it would have been, plus its own narrowing.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TaskSpawnItem {
    pub call: TaskSpawnCall,
    /// Extra constraints for **this** job, appended after the shared ones.
    pub constraints: Vec<String>,
    /// Extra acceptance checks for **this** job, appended after the shared ones.
    pub acceptance: Vec<String>,
}

/// A whole batch: one shared brief and 2–4 role jobs.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TaskBatchCall {
    pub shared: SharedBrief,
    pub items: Vec<TaskSpawnItem>,
}

/// What the tool parsed: one child, or a batch of them.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum SpawnShape {
    Single(TaskSpawnCall),
    Batch(TaskBatchCall),
}

/// One line of a batch answer, in **input order**.
///
/// `started` with a `task_id`, or `not_started` with the reason — never both, never neither.
/// A caller reading this cannot mistake "we did not start it" for "it is running".
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct BatchItemReply {
    pub index: usize,
    pub role_id: String,
    pub task_id: Option<String>,
    /// Running now.
    pub started: bool,
    /// Accepted, waiting for a slot: a real task id, no error, and not started yet. The queue is
    /// the service's; this is only how the answer says so.
    pub queued: bool,
    pub error: Option<String>,
}

/// The batch answer. `refusal` = the whole call was refused **before any side effect**; then
/// `items` is empty. Otherwise every input has exactly one entry.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct BatchReply {
    pub refusal: Option<String>,
    pub items: Vec<BatchItemReply>,
}

/// What the parent gets back. The three time/request numbers are the **granted** ones, not the
/// asked ones: a caller that is told what it asked for cannot tell a clamp from a grant.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TaskSpawnReply {
    pub task_id: String,
    pub status: String,
    pub child_session_id: String,
    pub granted_requests: u64,
    pub wall_clock_ms: u64,
    pub tool_time_ms: u64,
    /// The built-in role id the child actually runs as, when the fish school assigned one.
    pub role_id: Option<String>,
}

/// `task.resume`: which child, and what the parent wants it to do next.
///
/// There is deliberately **no** `roleId`, no `model` and no budget here: a resume continues the
/// child that already ran, with the identity/session/budget it was accepted with. Naming a role
/// or a model would be "start a different child", which is `task.spawn`.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TaskResumeCall {
    pub parent_turn_id: String,
    pub parent_session_id: String,
    pub task_id: String,
    /// What the parent wants next, in its own words. Appended to the child's own conversation —
    /// the child keeps its session, so the model still holds what it had already done.
    pub prompt: String,
}

/// What a resume answered. `status` is `running` (it started now) or `queued` (accepted, waiting
/// for a slot); `child_session_id` is the **same** session it had before.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TaskResumeReply {
    pub task_id: String,
    pub status: String,
    pub child_session_id: String,
    pub queued: bool,
}

/// `task.send`: parent -> running child work guidance for one run generation.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TaskSendCall {
    pub parent_turn_id: String,
    /// The caller's own identity: session/branch/turn/operation scope and provenance.
    pub identity: pet_kernel::Identity,
    pub task_id: String,
    pub message: String,
    /// When stated, the send is refused unless it still names the running generation.
    pub run_generation: Option<u64>,
    pub operation_id: Option<String>,
}

/// `task.send`/`task.respond`: where one durable message write stands.
///
/// The write and its publication are two facts, and only the pair answers "did the message
/// happen". Flattening them is what let a message that the store had already made durable be
/// reported as `not_started`: the model retried a message that had landed, and the reader
/// that only needed the publish was told the message did not exist.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum MessageDelivery {
    /// The row is durable and published: every reader sees the message now.
    Published,
    /// The row is durable and not published yet, so no reader sees it until the branch's next
    /// publish advances its watermark over the row. Replaying the same operation writes
    /// nothing; repeating the call as a new operation may write a new message.
    Durable,
    /// The row may be durable, but the write could not confirm it: a read the write depends on
    /// failed. Only a replay of the same operation is deduplicated; a new operation may write
    /// a new message.
    Unconfirmed,
    /// Nothing durable exists for this message.
    NotWritten,
}

/// What `task.send` accepted. The receipt is the one the child's next request projects.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TaskSendReply {
    pub task_id: String,
    pub message_id: String,
    pub run_generation: u64,
    pub receipt: String,
    /// How far the message's own write got.
    pub delivery: MessageDelivery,
    /// The store's own words when `delivery` is not `Published`; empty when it is.
    pub detail: String,
}

/// `task.respond`: child -> parent structured message, distinct from a terminal result.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TaskRespondCall {
    pub kind: String,
    pub summary: String,
    pub message: String,
    pub identity: pet_kernel::Identity,
    pub operation_id: Option<String>,
}

/// What `task.respond` accepted. Parents read the receipt on their next request / wait.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TaskRespondReply {
    pub task_id: String,
    pub response_id: String,
    pub response_kind: String,
    pub run_generation: u64,
    pub receipt: String,
    /// How far the message's own write got.
    pub delivery: MessageDelivery,
    /// The store's own words when `delivery` is not `Published`; empty when it is.
    pub detail: String,
}

/// The wire name of one delivery state, as the answer and its details carry it.
pub fn delivery_name(delivery: MessageDelivery) -> &'static str {
    match delivery {
        MessageDelivery::Published => "published",
        MessageDelivery::Durable => "durable",
        MessageDelivery::Unconfirmed => "unconfirmed",
        MessageDelivery::NotWritten => "not_written",
    }
}

/// What replaying a message tool call really does.
///
/// A message's id includes the tool call's operation id, and the loop gives every new call a
/// new operation id. Only a replay of the same operation is deduplicated; repeating the call
/// with the same arguments in a later operation can write a second message.
const MESSAGE_RETRY_NOTE: &str = "only a replay of the same operation is deduplicated; \
     repeating this call in a new operation may write a new message";

/// The answer for a message whose write did not simply publish.
///
/// `what` names the message without claiming its fate ("guidance for child t (run 1)"); the
/// three non-published states each have their own truthful sentence, and none of them says
/// nothing happened when a row exists. None of the states promises that a repeat writes
/// nothing: only the same operation is idempotent.
fn message_execution(
    delivery: MessageDelivery,
    detail: &str,
    what: String,
    mut body: Value,
) -> ToolExecution {
    body["delivery"] = json!(delivery_name(delivery));
    body["retryIdempotent"] = json!(false);
    body["retryNote"] = json!(MESSAGE_RETRY_NOTE);
    match delivery {
        MessageDelivery::Published => {
            body["status"] = json!("success");
            let output = serde_json::to_vec_pretty(&body).unwrap_or_default();
            let mut execution = ToolExecution::succeeded(
                format!(
                    "{what} is written and visible at the next model boundary; {MESSAGE_RETRY_NOTE}"
                ),
                output,
            );
            execution.side_effect_started = true;
            execution.details = Some(json!({
                "delivery": delivery_name(delivery),
                "retryIdempotent": false,
            }));
            execution
        }
        MessageDelivery::Durable | MessageDelivery::Unconfirmed => {
            body["status"] = json!(delivery_name(delivery));
            let output = serde_json::to_vec_pretty(&body).unwrap_or_default();
            let summary = match delivery {
                MessageDelivery::Durable => format!(
                    "{what} is written durably but not visible yet: it becomes visible with the \
                     branch's next publish; {MESSAGE_RETRY_NOTE} ({detail})"
                ),
                _ => format!(
                    "{what} delivery is unconfirmed: the write could not confirm that the \
                     message is visible; {MESSAGE_RETRY_NOTE} ({detail})"
                ),
            };
            // The row exists (or may), so the execution started and the delivery is not
            // confirmed. `not_started` here would be the lie this batch removes.
            let mut execution = ToolExecution::succeeded(summary, output);
            execution.outcome = Outcome::Failed;
            execution.error_class = Some(ErrorClass::ExternalError);
            execution.side_effect_started = true;
            execution.details = Some(json!({
                "delivery": delivery_name(delivery),
                "retryIdempotent": false,
            }));
            execution
        }
        MessageDelivery::NotWritten => {
            body["status"] = json!("failed");
            body["error"] = json!(detail);
            let output = serde_json::to_vec_pretty(&body).unwrap_or_default();
            let mut execution = ToolExecution::not_started(
                ErrorClass::ExternalError,
                format!("{what} was not written ({detail})"),
            );
            execution.output = Some(output);
            execution.details = Some(json!({
                "delivery": delivery_name(delivery),
                "retryIdempotent": false,
            }));
            execution
        }
    }
}

/// The answer for a call refused before any write was attempted.
fn refusal_execution(what: &str, reason: String) -> ToolExecution {
    let mut execution = ToolExecution::not_started(ErrorClass::PermissionDenied, reason.clone());
    execution.summary = format!("{what} was not written: {reason}");
    execution.output = Some(
        serde_json::to_vec_pretty(&json!({
            "status": "failed",
            "delivery": "not_written",
            "error": reason,
        }))
        .unwrap_or_default(),
    );
    execution.details = Some(json!({"delivery": "not_written", "retryIdempotent": false}));
    execution
}

/// The port a child runner binds to its own task run.
pub trait TaskRespondControl: Send + Sync {
    fn respond(&self, call: TaskRespondCall) -> Result<TaskRespondReply, String>;
}

/// What a delivery-time merge preparation found.
///
/// The delivery path reads this instead of waiting: the closing wait is the one owner of the
/// turn's idle/wall/cancel budget, and a second wait at delivery time is how a cancelled or
/// wall-expired turn ended up sleeping another window and then merging a late result under an
/// answer that never saw it.
#[derive(Clone, Debug)]
pub enum MergeReadiness {
    /// No child of this turn still holds the delivery join. `Some` is a frozen proposal the
    /// model is asked to approve; `None` means there is nothing write-capable to merge.
    Ready(Option<crate::task_merge::MergeProposal>),
    /// A non-detached child of this turn has not settled. The names are those children.
    Pending { running: Vec<String> },
    /// A settled, write-capable result has not been adopted by an answered request yet.
    /// Merging it now would land work under an answer that never saw it; the result stays
    /// offered for adoption instead.
    Changed {
        task_id: String,
        result_revision: u64,
    },
}

/// What a delivery-time merge preparation refuses with when a settled result has not been
/// adopted by an answered request yet.
///
/// `Changed` is not "nothing to do". A delivery that reads it as an empty answer hands over
/// the old draft while a published generation is still owed an adoption, so the refusal
/// carries the receipt as text: the caller either spends one round folding the result into
/// its answer, or names it as pending when the budget cannot buy that round.
const ADOPTION_REFUSAL: &str =
    "the child result must be folded into an answered request before it can be merged";

/// The refusal for one [`MergeReadiness::Changed`] receipt.
pub fn adoption_refusal(task_id: &str, result_revision: u64) -> String {
    format!(
        "{ADOPTION_REFUSAL}: {}",
        result_reference(task_id, result_revision)
    )
}

/// The `taskId@revision` receipt an [`adoption_refusal`] names, or `None` for another error.
///
/// One parser for the one spelling, so a caller never matches on prose it does not own.
pub fn adoption_refusal_receipt(message: &str) -> Option<String> {
    let rest = message.strip_prefix(ADOPTION_REFUSAL)?;
    let (task_id, revision) = parse_result_ref(rest.trim().trim_start_matches(':').trim()).ok()?;
    Some(format!("{task_id}@{revision}"))
}

/// The `task-result://` reference a result line prints, for one receipt.
fn result_reference(task_id: &str, result_revision: u64) -> String {
    format!("task-result://{task_id}/{result_revision}")
}

/// One `task.read` request after parsing: the task id, an exact revision when asked, and the
/// original `resultRef` when the caller used one. `taskId` alone means the newest revision
/// visible to the caller's branch.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct TaskReadRequest {
    pub task_id: String,
    pub revision: Option<u64>,
    pub result_ref: Option<String>,
}

/// Parses `task-result://<taskId>/<revision>` into its two facts.
pub fn parse_result_ref(text: &str) -> Result<(String, u64), String> {
    let rest = text
        .trim()
        .strip_prefix("task-result://")
        .ok_or_else(|| {
            format!("`{text}` is not a resultRef; a result line prints one as `task-result://<taskId>/<revision>`")
        })?;
    let (task_id, revision) = rest.rsplit_once('/').ok_or_else(|| {
        format!(
            "`{text}` is missing the revision at the end of `task-result://<taskId>/<revision>`"
        )
    })?;
    if task_id.trim().is_empty() {
        return Err(format!("`{text}` names no task id"));
    }
    let revision = revision.parse::<u64>().map_err(|_| {
        format!("`{text}` has no numeric revision; expected `task-result://<taskId>/<revision>`")
    })?;
    if revision == 0 {
        return Err(format!("`{text}` names revision 0; revisions start at 1"));
    }
    Ok((task_id.to_string(), revision))
}

/// Parses the model's `task.read` arguments: `taskId`, `revision`, and/or `resultRef`.
///
/// A `resultRef` from a summary line is usable on its own; when it is combined with `taskId`
/// or `revision`, they must agree — a mismatching reference is refused instead of silently
/// reading a different result than the caller named.
pub fn parse_read_arguments(arguments: &Value) -> Result<TaskReadRequest, ToolError> {
    if !arguments.is_object() {
        return Err(ToolError::invalid_input(
            "task.read arguments must be an object",
        ));
    }
    let raw_task = arguments.get("taskId");
    let task_id = match raw_task {
        None | Some(Value::Null) => None,
        Some(Value::String(text)) if !text.trim().is_empty() => Some(text.trim().to_string()),
        Some(Value::String(_)) => {
            return Err(ToolError::invalid_input(
                "`taskId` must be a non-empty string",
            ))
        }
        Some(_) => {
            return Err(ToolError::invalid_input(
                "`taskId` must be a string (the id `task.spawn` answered with)",
            ))
        }
    };
    let raw_revision = arguments.get("revision");
    let revision = match raw_revision {
        None | Some(Value::Null) => None,
        Some(value) => match value.as_u64() {
            Some(0) => {
                return Err(ToolError::invalid_input(
                    "`revision` starts at 1; 0 is not a result revision",
                ))
            }
            Some(value) => Some(value),
            None => {
                return Err(ToolError::invalid_input(
                    "`revision` must be a non-negative integer result revision",
                ))
            }
        },
    };
    let raw_ref = arguments.get("resultRef");
    let result_ref = match raw_ref {
        None | Some(Value::Null) => None,
        Some(Value::String(text)) if !text.trim().is_empty() => Some(text.trim().to_string()),
        Some(Value::String(_)) => {
            return Err(ToolError::invalid_input(
                "`resultRef` must be a non-empty string",
            ))
        }
        Some(_) => {
            return Err(ToolError::invalid_input(
                "`resultRef` must be a string (`task-result://<taskId>/<revision>`)",
            ))
        }
    };
    let (ref_task, ref_revision) = match &result_ref {
        Some(text) => {
            let (task, revision) = parse_result_ref(text).map_err(ToolError::invalid_input)?;
            (Some(task), Some(revision))
        }
        None => (None, None),
    };
    if let (Some(given), Some(from_ref)) = (&task_id, &ref_task) {
        if given != from_ref {
            return Err(ToolError::invalid_input(format!(
                "`taskId` `{given}` does not match the task in `resultRef` (`{from_ref}`)"
            )));
        }
    }
    if let (Some(given), Some(from_ref)) = (revision, ref_revision) {
        if given != from_ref {
            return Err(ToolError::invalid_input(format!(
                "`revision` {given} does not match the revision in `resultRef` ({from_ref})"
            )));
        }
    }
    let resolved_task = task_id.or(ref_task).ok_or_else(|| {
        ToolError::invalid_input(
            "`taskId` is required (or pass the `resultRef` printed on a task result line)",
        )
    })?;
    Ok(TaskReadRequest {
        task_id: resolved_task,
        revision: revision.or(ref_revision),
        result_ref,
    })
}

/// The port the harness implements. Synchronous reads, asynchronous spawn (a child starts a turn).
pub trait TaskControl: Send + Sync {
    fn spawn(&self, call: TaskSpawnCall) -> BoxFut<'_, Result<TaskSpawnReply, String>>;
    fn prepare_merge<'a>(
        &'a self,
        _identity: &'a pet_kernel::Identity,
    ) -> BoxFut<'a, Result<MergeReadiness, String>> {
        Box::pin(async { Ok(MergeReadiness::Ready(None)) })
    }
    fn merge_proposal(
        &self,
        _identity: &pet_kernel::Identity,
        _digest: &str,
    ) -> Result<crate::task_merge::MergeProposal, String> {
        Err("merge unavailable".into())
    }
    fn recheck_merge(&self, _identity: &pet_kernel::Identity, _digest: &str) -> Result<(), String> {
        Err("merge unavailable".into())
    }
    fn commit_merge(&self, _identity: &pet_kernel::Identity, _digest: &str) -> ToolExecution {
        ToolExecution::not_started(ErrorClass::PermissionDenied, "merge unavailable")
    }
    /// Start a **batch**: 2–4 role jobs under one brief.
    ///
    /// The default refuses, so a deployment (or a double) that only implements the single shape
    /// keeps working and says so instead of pretending it ran a batch.
    fn spawn_batch(&self, _call: TaskBatchCall) -> BoxFut<'_, Result<BatchReply, String>> {
        Box::pin(async { Err("this deployment cannot start a batch of children".to_string()) })
    }
    /// Continue a terminal child on its own identity. The default refuses, so a deployment (or
    /// a double) that cannot resume says so instead of pretending.
    fn resume(&self, _call: TaskResumeCall) -> BoxFut<'_, Result<TaskResumeReply, String>> {
        Box::pin(async { Err("this deployment cannot resume a child task".to_string()) })
    }
    /// Deliver work guidance to one **running** child at its next safe model boundary. The
    /// default refuses, so a deployment without task messages never answers with a fake success.
    fn send(&self, _call: TaskSendCall) -> BoxFut<'_, Result<TaskSendReply, String>> {
        Box::pin(async { Err("this deployment cannot send guidance to a child task".to_string()) })
    }
    /// Whether this deployment's fish school is enabled, so `task.spawn` should advertise the
    /// automatic (no manual `roleId`) contract. The default is `false`: deployments and test
    /// doubles without a school keep the legacy schema byte for byte.
    fn auto_roles(&self) -> bool {
        false
    }
    fn list(&self, parent_turn_id: &str) -> Value;
    fn read(&self, task_id: &str) -> Result<Value, String>;
    /// Reads one task result within the caller's visible lineage. The default keeps test
    /// doubles that only implement [`TaskControl::read`] working with the requested task id.
    fn read_in_scope(
        &self,
        request: &TaskReadRequest,
        _identity: &pet_kernel::Identity,
    ) -> Result<Value, String> {
        self.read(&request.task_id)
    }
    fn cancel(&self, task_id: &str) -> Result<Value, String>;
    /// What the parent must do with children still running when it ends.
    fn finish(&self, parent_turn_id: &str, background: bool) -> BoxFut<'_, Result<Value, String>>;
}

fn int_argument(arguments: &Value, key: &str) -> Option<u64> {
    arguments.get(key).and_then(Value::as_u64)
}

fn string_argument(arguments: &Value, key: &str) -> Option<String> {
    arguments
        .get(key)
        .and_then(Value::as_str)
        .map(str::to_string)
}

/// A list that must be **entirely strings** — for the batch brief only.
///
/// `constraints` / `acceptance` are sentences the children will be judged by. The lenient reader
/// below drops a number or an object silently, which would hand the children a brief the parent
/// never wrote (and the model would have no idea its seventh constraint was thrown away). A
/// malformed entry is refused here, before any side effect.
///
/// The old single-spawn fields keep the lenient reader on purpose: tightening `allowedPaths` is a
/// different contract change, with its own reasons and tests, and it is not part of this one.
fn string_list_strict(arguments: &Value, key: &str) -> Result<Vec<String>, ToolError> {
    let Some(value) = arguments.get(key) else {
        return Ok(Vec::new());
    };
    let Some(items) = value.as_array() else {
        return Err(ToolError::invalid_input(format!(
            "`{key}` must be a list of sentences (strings), not a single value"
        )));
    };
    let mut out = Vec::with_capacity(items.len());
    for (index, item) in items.iter().enumerate() {
        let Some(text) = item.as_str() else {
            return Err(ToolError::invalid_input(format!(
                "`{key}[{index}]` is not a string: every entry of `{key}` is one sentence"
            )));
        };
        out.push(text.to_string());
    }
    Ok(out)
}

fn string_list(arguments: &Value, key: &str) -> Option<Vec<String>> {
    arguments.get(key).and_then(Value::as_array).map(|items| {
        items
            .iter()
            .filter_map(Value::as_str)
            .map(str::to_string)
            .collect()
    })
}

fn parse_mode(arguments: &Value) -> Result<String, ToolError> {
    let text =
        string_argument(arguments, "workspaceMode").unwrap_or_else(|| "read_only".to_string());
    match text.as_str() {
        "read_only" | "isolated_write" => Ok(text),
        other => Err(ToolError::invalid_input(format!(
            "workspaceMode `{other}` is not one this build understands; use `read_only` (the child \
             shares your files and must not write) or `isolated_write` (the child gets its own \
             copy and you merge the result)"
        ))),
    }
}

/// The whole spawn call, validated the same way in `prepare` and `execute`, so what was handed to
/// the service is what the caller saw.
/// `task.spawn` in **either** shape: one child (`task`), or a batch (`shared` + `tasks`).
///
/// One entry point so the two spellings cannot drift: a batch item is parsed by the same
/// [`spawn_call`] a single spawn uses, which is why `model`/`provider` are refused in an item for
/// exactly the same reason they are refused at the top level.
pub fn spawn_shape(arguments: &Value, ctx: &ToolContext) -> Result<SpawnShape, ToolError> {
    if arguments.get("tasks").is_none() {
        return spawn_call(arguments, ctx).map(SpawnShape::Single);
    }
    batch_call(arguments, ctx).map(SpawnShape::Batch)
}

/// The five words that name a **model or an endpoint** instead of a role.
///
/// One list and one wording, used by **both** shapes: a single spawn refuses them, and so does a
/// batch — at its top level *and* inside every item. Silently ignoring one would let the caller
/// believe it chose a model while the children ran the roles' models.
const MODEL_ARGUMENTS: &[&str] = &["model", "modelId", "provider", "baseUrl", "connectionId"];

fn refuse_model_arguments(arguments: &Value) -> Result<(), ToolError> {
    for forbidden in MODEL_ARGUMENTS {
        if arguments.get(*forbidden).is_some() {
            return Err(ToolError::invalid_input(format!(
                "`{forbidden}` is not a spawn argument: a child's role and model are chosen automatically by the harness from the user's configuration; `roleId` does not select a model either"
            )));
        }
    }
    Ok(())
}

fn batch_call(arguments: &Value, ctx: &ToolContext) -> Result<TaskBatchCall, ToolError> {
    // The same refusal a single spawn makes, at the batch's own top level: an ignored `model`
    // here is a caller believing it chose one.
    refuse_model_arguments(arguments)?;
    let raw = arguments
        .get("tasks")
        .and_then(Value::as_array)
        .ok_or_else(|| {
            ToolError::invalid_input("`tasks` must be a list of 2–4 jobs, one per role")
        })?;
    // A **written** list longer than the cap is refused before anything is parsed: no shard
    // arithmetic can bring five items back under four, and the answer should not depend on
    // which item happened to be malformed.
    if raw.len() > MAX_BATCH_ITEMS {
        return Err(ToolError::invalid_input(format!(
            "a batch carries at most {MAX_BATCH_ITEMS} jobs; split a bigger plan across turns instead of one call"
        )));
    }
    let shared = shared_brief(arguments.get("shared"))?;
    if shared.is_empty() {
        return Err(ToolError::invalid_input(
            "`shared` needs a `goal` (and optionally `constraints` / `acceptance`): every child of a batch is working toward the same stated goal, and it is written once",
        ));
    }
    let mut items: Vec<TaskSpawnItem> = Vec::new();
    // The input item each expanded entry came from, so a refusal still names the job the caller
    // wrote (`tasks[1]`) and not a copy number it never sees (`tasks[3]`).
    let mut origins: Vec<usize> = Vec::new();
    let mut seen: Vec<(String, String)> = Vec::new();
    for (position, item) in raw.iter().enumerate() {
        item.as_object().ok_or_else(|| {
            ToolError::invalid_input(format!(
                "`tasks[{position}]` must be an object with at least `task`"
            ))
        })?;
        // The same parse a single spawn uses: it refuses `model`/`provider`, an empty `task`,
        // too many paths and a budget it cannot honour — one implementation, one set of words.
        let call = spawn_call(item, ctx).map_err(|error| {
            ToolError::invalid_input(format!("`tasks[{position}]`: {}", error.message))
        })?;
        let role_id = call.role_id.clone().unwrap_or_default();
        let shards = shard_count(item, position)?;
        // A shard inherits the item's `allowedPaths`, so the copies of an `isolated_write` item
        // would claim the *same* files in four separate snapshots — the one thing the write
        // conflict rule exists to refuse, and it would be refused again a few lines below with
        // expanded indices the caller never wrote. Refuse it here, in the caller's own terms.
        if shards > 1 && call.workspace_mode_is_write() {
            return Err(ToolError::invalid_input(format!(
                "`tasks[{position}]` asks for {shards} shards and works in its own copy of the \
                 workspace (`isolated_write`): the copies would claim the same files and their \
                 results would conflict at merge time. Give it one copy, or send it as `read_only`"
            )));
        }
        let item_brief = |key: &str| {
            string_list_strict(item, key).map_err(|error| {
                ToolError::invalid_input(format!("`tasks[{position}]`: {}", error.message))
            })
        };
        let constraints = item_brief("constraints")?;
        let acceptance = item_brief("acceptance")?;
        // **Expand here**, before the duplicate pre-check and before the service sees anything:
        // k copies are k ordinary children, so the queue, the budget, the events, cancel and
        // resume keep working on the shape they already know. The suffix is what makes them
        // distinct jobs — without it the duplicate rule would (rightly) call them one job.
        for shard in 1..=shards {
            let mut call = call.clone();
            if shards > 1 {
                call.task = format!("{}（{shard}/{shards}）", call.task.trim_end());
                if call.task.chars().count() > MAX_INSTRUCTION_CHARS {
                    return Err(ToolError::invalid_input(format!(
                        "`tasks[{position}]` is {MAX_INSTRUCTION_CHARS} characters — the longest a \
                         job may be — and the `（k/N）` mark its shards carries pushes it over; \
                         point the children at a file instead of a long instruction"
                    )));
                }
            }
            let pair = (role_id.clone(), call.task.trim().to_string());
            if seen.contains(&pair) {
                let repeat = if role_id.is_empty() {
                    "the previous job word for word".to_string()
                } else {
                    format!("role `{role_id}` with the same job")
                };
                return Err(ToolError::invalid_input(format!(
                    "`tasks[{position}]` repeats {repeat}; two identical \n jobs on one role are one job — say what differs (or drop the second)"
                )));
            }
            seen.push(pair);
            origins.push(position);
            items.push(TaskSpawnItem {
                call,
                constraints: constraints.clone(),
                acceptance: acceptance.clone(),
            });
        }
    }
    // The cap is on children, and it is checked after expansion for the same reason the minimum
    // is: one item with `shards: 3` is a batch of three.
    if items.len() < MIN_BATCH_ITEMS {
        return Err(ToolError::invalid_input(format!(
            "a batch needs at least {MIN_BATCH_ITEMS} jobs; for one job send `task` alone — that is the plain spawn and it stays exactly as it was"
        )));
    }
    if items.len() > MAX_BATCH_ITEMS {
        return Err(ToolError::invalid_input(format!(
            "`shards` expands this batch to {} children; one call may ask for at most \
             {MAX_BATCH_ITEMS}. Send fewer copies, or split the work across turns",
            items.len()
        )));
    }
    if let Some((first, second, path)) = conflicting_writes(&items) {
        let (first, second) = (origins[first], origins[second]);
        return Err(ToolError::invalid_input(format!(
            "`tasks[{first}]` and `tasks[{second}]` both work in their own copy of `{path}` \n (`isolated_write`): their results would conflict at merge time. Give them disjoint \n paths, or let one of them be `read_only`"
        )));
    }
    Ok(TaskBatchCall { shared, items })
}

/// `tasks[position].shards`, as the number of copies to run. `1` when it is absent.
///
/// Validated here rather than clamped, in the caller's own words: a model that sent `1` meant
/// "one copy, but spelled it out", and a model that sent `9` meant a batch this call cannot
/// describe. Silently choosing either would hand it a shape it did not ask for.
fn shard_count(item: &Value, position: usize) -> Result<usize, ToolError> {
    match item.get("shards") {
        None | Some(Value::Null) => Ok(1),
        Some(Value::Number(number)) => match number.as_u64() {
            Some(count) if (MIN_SHARDS as u64..=MAX_SHARDS as u64).contains(&count) => {
                Ok(count as usize)
            }
            _ => Err(ToolError::invalid_input(format!(
                "`tasks[{position}].shards` is {number}; it takes {MIN_SHARDS}–{MAX_SHARDS} copies of this job — leave it out for one, and write another item for a different job"
            ))),
        },
        Some(_) => Err(ToolError::invalid_input(format!(
            "`tasks[{position}].shards` is how many copies of this job to run: send an integer \
             {MIN_SHARDS}–{MAX_SHARDS}, or leave it out"
        ))),
    }
}

fn shared_brief(value: Option<&Value>) -> Result<SharedBrief, ToolError> {
    let Some(value) = value else {
        return Ok(SharedBrief::default());
    };
    value.as_object().ok_or_else(|| {
        ToolError::invalid_input(
            "`shared` must be an object with `goal` / `constraints` / `acceptance`",
        )
    })?;
    Ok(SharedBrief {
        goal: string_argument(value, "goal")
            .unwrap_or_default()
            .trim()
            .to_string(),
        constraints: string_list_strict(value, "constraints")?,
        acceptance: string_list_strict(value, "acceptance")?,
    })
}

/// The first pair of items whose isolated copies overlap, with the path they share.
///
/// Two `isolated_write` children that may touch the same files are two results that cannot both
/// be merged; saying so here is cheaper than the conflict they would produce later. An item with
/// no `allowedPaths` may touch **anything**, so it conflicts with every other write item.
fn conflicting_writes(items: &[TaskSpawnItem]) -> Option<(usize, usize, String)> {
    let writes: Vec<(usize, &[String])> = items
        .iter()
        .enumerate()
        .filter(|(_, item)| item.call.workspace_mode_is_write())
        .map(|(index, item)| (index, item.call.allowed_paths.as_slice()))
        .collect();
    conflicting_write_overlap(&writes)
}

/// The shared isolated-write overlap rule.
///
/// `writes` are `(item_index, allowed_paths)` pairs for the jobs that run in their own
/// workspace copy. Returns the first pair whose paths overlap and the shared path. The tool
/// layer and the service preflight both call this one function, so a caller that bypasses the
/// tool cannot start a batch the tool would have refused, and the two cannot drift apart.
pub fn conflicting_write_overlap(writes: &[(usize, &[String])]) -> Option<(usize, usize, String)> {
    for (first, (first_index, first_paths)) in writes.iter().enumerate() {
        for (second_index, second_paths) in writes.iter().skip(first + 1) {
            for left in path_roots(first_paths) {
                for right in path_roots(second_paths) {
                    if let Some(shared) = overlapping(&left, &right) {
                        return Some((*first_index, *second_index, shared));
                    }
                }
            }
        }
    }
    None
}

fn path_roots(paths: &[String]) -> Vec<String> {
    if paths.is_empty() {
        // No narrowing = the whole workspace, spelled as one root.
        return vec![String::new()];
    }
    paths
        .iter()
        .map(|path| normalize_path(path))
        .collect::<Vec<_>>()
}

fn normalize_path(path: &str) -> String {
    let text = path.trim().replace('\\', "/");
    text.trim_matches('/').to_string()
}

/// Two rooted paths share territory when one is the other or a parent of it.
fn overlapping(left: &str, right: &str) -> Option<String> {
    if left.is_empty() || right.is_empty() {
        // A whole-workspace write overlaps with everything, including another whole-workspace one.
        let named = if left.is_empty() { right } else { left };
        return Some(if named.is_empty() {
            "the workspace".to_string()
        } else {
            named.to_string()
        });
    }
    let inside = |inner: &str, outer: &str| {
        inner == outer || (inner.starts_with(outer) && inner[outer.len()..].starts_with('/'))
    };
    if inside(left, right) {
        return Some(right.to_string());
    }
    if inside(right, left) {
        return Some(left.to_string());
    }
    None
}

pub fn spawn_call(arguments: &Value, ctx: &ToolContext) -> Result<TaskSpawnCall, ToolError> {
    let task = string_argument(arguments, "task").unwrap_or_default();
    if task.trim().is_empty() {
        return Err(ToolError::invalid_input(
            "`task` is the instruction the child works on; it cannot be empty",
        ));
    }
    if task.chars().count() > MAX_INSTRUCTION_CHARS {
        return Err(ToolError::invalid_input(format!(
            "`task` is longer than {MAX_INSTRUCTION_CHARS} characters; the child gets your words, \
             not a document — point it at a file instead"
        )));
    }
    let workspace_mode = parse_mode(arguments)?;
    let allowed_paths = string_list(arguments, "allowedPaths").unwrap_or_default();
    if allowed_paths.len() > MAX_ALLOWED_PATHS {
        return Err(ToolError::invalid_input(format!(
            "at most {MAX_ALLOWED_PATHS} allowed paths; a child that needs more than that should \
             be given a directory"
        )));
    }
    let budget = arguments.get("budget");
    let model_requests = int_argument(arguments, "budget")
        .or_else(|| {
            budget
                .and_then(|b| b.get("modelRequests"))
                .and_then(Value::as_u64)
        })
        .unwrap_or(4);
    if model_requests == 0 {
        return Err(ToolError::invalid_input(
            "a child with a 0-request budget could never call the model; ask for at least 1",
        ));
    }
    let wall_clock_ms = budget
        .and_then(|b| b.get("wallClockMs"))
        .and_then(Value::as_u64);
    let tool_seconds = budget
        .and_then(|b| b.get("toolSeconds"))
        .and_then(Value::as_u64);
    let deadline_ms = int_argument(arguments, "deadlineMs");
    // A role is a **name**, not a model: `roleId` must be a non-empty string, and the model it
    // implies is read by the service from the committed directory. Sending `""` or a number is
    // a malformed call, not "no role" — that would silently run the parent's model.
    // A spawn names a **role**, never a model. Silently ignoring `model`/`provider` here
    // would let a model believe it chose one while the child ran something else, so they are
    // refused by name: the words that would change the answer are the words that are wrong.
    refuse_model_arguments(arguments)?;
    let role_id = match arguments.get("roleId") {
        None | Some(Value::Null) => None,
        Some(Value::String(text)) if !text.trim().is_empty() => Some(text.trim().to_string()),
        Some(_) => {
            return Err(ToolError::invalid_input(
                "`roleId` must be the id of a role you were given (a non-empty string); the model that role uses comes from the user's configuration, not from this call",
            ))
        }
    };
    let detach = match arguments.get("detach") {
        None | Some(Value::Null) => false,
        Some(Value::Bool(value)) => *value,
        Some(_) => {
            return Err(ToolError::invalid_input(
                "`detach` is a yes/no: send true to let this child keep running after your \
                 answer, or leave it out. It is not a duration or a mode name",
            ))
        }
    };
    Ok(TaskSpawnCall {
        parent_turn_id: ctx
            .identity
            .turn_id
            .clone()
            .unwrap_or_else(|| format!("{}/{}", ctx.identity.session_id, ctx.identity.branch_id)),
        parent_session_id: ctx.identity.session_id.clone(),
        workspace_root: pet_kernel::paths::display_path(&ctx.workspace_root),
        // The parent's shell has no say here: the fence is the service's, and this field only
        // carries the model's own ask so a refusal can name it.
        task,
        workspace_mode,
        allowed_paths,
        model_requests,
        wall_clock_ms: wall_clock_ms.filter(|value| *value > 0),
        tool_seconds: tool_seconds.filter(|value| *value > 0),
        deadline_ms: deadline_ms.filter(|value| *value > 0),
        role_id,
        detach,
    })
}

fn observation(ctx: &ToolContext, tool: &str) -> TargetObservation {
    TargetObservation {
        normalized: format!(
            "{tool}:{}/{}",
            ctx.identity.session_id, ctx.identity.branch_id
        ),
        target_kind: TargetKind::Unknown,
        version_state: VersionState::Unknown,
        version: None,
        object_identity: Some(format!(
            "{tool}:{}/{}",
            ctx.identity.session_id, ctx.identity.branch_id
        )),
    }
}

fn task_id_argument(arguments: &Value) -> Result<String, ToolError> {
    string_argument(arguments, "taskId").ok_or_else(|| {
        ToolError::invalid_input("`taskId` is required: it is the id `task.spawn` answered with")
    })
}

// ---------------------------------------------------------------------------
// task.spawn
// ---------------------------------------------------------------------------

pub struct TaskSpawn {
    control: Arc<dyn TaskControl>,
}

impl TaskSpawn {
    pub fn new(control: Arc<dyn TaskControl>) -> TaskSpawn {
        TaskSpawn { control }
    }
}

impl Tool for TaskSpawn {
    fn before_delivery<'a>(
        &'a self,
        identity: &'a pet_kernel::Identity,
    ) -> BoxFut<'a, Result<Option<pet_kernel::ports::ToolCallDraft>, String>> {
        Box::pin(async move {
            Ok(match self.control.prepare_merge(identity).await? {
                MergeReadiness::Ready(Some(plan)) => Some(pet_kernel::ports::ToolCallDraft {
                    call_index: 0,
                    tool_name: "task.merge".into(),
                    arguments: json!({"planDigest":plan.digest}),
                }),
                MergeReadiness::Ready(None) => None,
                // A settled, write-capable result no answered request has seen is not "nothing
                // to merge": delivering the old answer over it is exactly the case where the
                // child's work is neither adopted nor named pending. The refusal carries the
                // receipt so the caller can spend a round on adoption, or state it as pending
                // when the budget cannot buy one.
                MergeReadiness::Changed {
                    task_id,
                    result_revision,
                } => return Err(adoption_refusal(&task_id, result_revision)),
                MergeReadiness::Pending { running } => {
                    return Err(format!(
                        "child tasks have not settled, so no delivery-time merge was prepared: {}",
                        running.join(", ")
                    ));
                }
            })
        })
    }

    fn descriptor(&self) -> ToolDescriptor {
        let auto_roles = self.control.auto_roles();
        let mut parameters = json!({
            "type": "object",
            // Two shapes, and a schema has to say so: one child (`task`) or a batch
            // (`tasks`). `required` cannot express "one of these", so the rule is `anyOf`
            // and the parser refuses a call that satisfies neither.
            "anyOf": [{"required": ["task"]}, {"required": ["tasks"]}],
            "description": "One child (`task`, optional `roleId`) or batch (`shared`+`tasks`: 2-4 children after `shards`, one goal).",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "Child's one job; doesn't see this conversation. Omit with `tasks`."
                },
                "shared": {
                    "type": "object",
                    "description": "Batch brief: `goal` what batch achieves, `constraints` limits all, `acceptance` defines done; required with `tasks`.",
                    "properties": {
                        "goal": {"type": "string"},
                        "constraints": {"type": "array", "items": {"type": "string"}},
                        "acceptance": {"type": "array", "items": {"type": "string"}}
                    }
                },
                "tasks": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 4,
                    "description": "Batch jobs in order: 2–4 **children** after `shards` expansion. Each takes single-spawn fields (`roleId` required) + own `constraints`/`acceptance` after shared. Duplicate job on a role or overlapping `isolated_write` paths refused.",
                    "items": {
                        "type": "object",
                        "required": ["roleId", "task"],
                        "properties": {
                            "roleId": {"type": "string"},
                            "task": {"type": "string"},
                            "shards": {
                                "type": "integer",
                                "minimum": 2,
                                "maximum": 4,
                                "description": "2–4 template copies: each own child/task id/budget reservation, `task` gets `（k/N）`; same role/paths/narrowing. Max 4/call after expansion (shards 3 + another only if unsharded). Omit for one; only `read_only` shards (`isolated_write` conflicts at merge)."
                            },
                            "constraints": {"type": "array", "items": {"type": "string"}},
                            "acceptance": {"type": "array", "items": {"type": "string"}},
                            "workspaceMode": {
                                "type": "string",
                                "enum": ["read_only", "isolated_write"]
                            },
                            "allowedPaths": {"type": "array", "items": {"type": "string"}},
                            "budget": {"type": "object"},
                            "deadlineMs": {"type": "integer"},
                            "detach": {
                                "type": "boolean",
                                "description": "Keep running after answer: turn neither waits nor cancels; result reaches later turn. Only while fish school on; takes slot, spends pool, stop stops."
                            }
                        }
                    }
                },
                "workspaceMode": {
                    "type": "string",
                    "enum": ["read_only", "isolated_write"],
                    "description": "read_only shares files, no writes (default); \
                                    isolated_write uses child's own copy."
                },
                "allowedPaths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Paths child may touch, workspace-relative; narrows only \
                                    your reach."
                },
                "budget": {
                    "type": "object",
                    "properties": {
                        "modelRequests": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "Model requests from your pool."
                        },
                        "wallClockMs": {
                            "type": "integer",
                            "minimum": 1000,
                            "description": "Optional total wall clock ms; enforced as stated \
                                            (there is no upper cap); tighter of it and parent \
                                            turn's explicit wall clock wins. Omit: child \
                                            inherits the parent turn's explicit wall clock if \
                                            one exists; neither = no total, works while \
                                            progressing. Out = failed, not success."
                        },
                        "toolSeconds": {
                            "type": "integer",
                            "minimum": 1,
                            "description": "Optional cumulative tool-time seconds; omit for no \
                                            total (only no-progress bound: 5 min stops). Out \
                                            stops and reports."
                        }
                    }
                },
                "deadlineMs": {
                    "type": "integer",
                    "minimum": 1000,
                    "description": "Absolute cap ms: tighter of this, `budget.wallClockMs`, \
                                    parent turn's explicit wall clock. Only to end sooner."
                }
            }
        });
        if auto_roles {
            if let Some(object) = parameters.as_object_mut() {
                object["description"] = json!(
                    "One child (`task`) or batch (`shared`+`tasks`: 2-4 children after `shards`, one goal). Harness picks role and model from job and `workspaceMode`."
                );
                let tasks = &mut object["properties"]["tasks"];
                tasks["description"] = json!(
                    "Batch jobs in order: 2–4 **children** after `shards` expansion. Each takes single-spawn fields + own `constraints`/`acceptance` after shared. Identical jobs on a role or overlapping `isolated_write` paths refused."
                );
                tasks["items"]["required"] = json!(["task"]);
                if let Some(properties) = tasks["items"]["properties"].as_object_mut() {
                    properties.remove("roleId");
                }
            }
        }
        ToolDescriptor {
            name: SPAWN_TOOL.to_string(),
            implementation_version: SPAWN_VERSION.to_string(),
            effect_class: EffectClass::Execute,
            risk_level: RiskLevel::Medium,
            // It starts work, so it is not read-only, but it is safe to start two: each child is
            // its own row with its own reservation and the service serialises the counter.
            read_only: false,
            concurrent_safe: true,
            timeout_ms: 30_000,
            max_output_bytes: ANSWER_BYTES,
            approval_requirement: ApprovalRequirement::None,
            description: "Start a child task on one job; returns id immediately; runs in \
                          parallel, reports summary + refs when done. `workspaceMode: read_only` \
                          shares files (no writes); `isolated_write` own workspace copy; merge \
                          conflicts reported, never overwritten. `task` instruction; \
                          `allowedPaths` limits touch; `budget.modelRequests` from your pool \
                          (may be less); `budget.wallClockMs`/`toolSeconds` optional. Omitted \
                          `budget.wallClockMs` does **not** mean no total when your turn has \
                          explicit wall clock: child inherits that bound (tighter wins), can't \
                          outlive its turn. Neither: no total wall clock/cumulative tool time; \
                          works while progressing, one tool call silent 5 min stops. Stated \
                          limit out = failure naming dimension. Concurrency: deployment \
                          `taskChildren` (0–4). Busy slots: spawn **queued** — real id, status \
                          `queued`, no budget reserved, starts in order as slots free; don't \
                          retry. Child can't start child. Only 0-children deployment refuses the call. \
                          Delegate only when work splits: shared files conflict at merge."
                .to_string(),
            parameters,
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        // **Both** shapes, through the one entry point `execute` also uses. A batch has no
        // top-level `task` (its jobs live in `tasks`), so reading every call as a single spawn
        // here refused the whole batch before `execute` could dispatch it — a shape the
        // descriptor advertises, rejected by the parser.
        spawn_shape(arguments, ctx)?;
        build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            observation(ctx, SPAWN_TOOL),
            None,
        )
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        // Spawning has no target that another actor can replace between approval and execution.
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "cancelled before start");
            }
            let shape = match spawn_shape(&prepared.arguments, &ctx) {
                Ok(shape) => shape,
                Err(error) => return ToolExecution::not_started(error.class, error.message),
            };
            if let SpawnShape::Batch(batch) = shape {
                return self.batch_execution(batch).await;
            }
            let SpawnShape::Single(call) = shape else {
                unreachable!("the batch branch returned above")
            };
            match self.control.spawn(call.clone()).await {
                Ok(reply) => {
                    let queued = reply.status == "queued";
                    let body = serde_json::to_vec_pretty(&json!({
                        "taskId": reply.task_id,
                        "status": reply.status,
                        // F3 Task 2: queued = accepted and waiting for a slot (real id, no
                        // reservation yet, starts by itself when one frees).
                        "queued": queued,
                        "childSessionId": reply.child_session_id,
                        "grantedRequests": reply.granted_requests,
                        "wallClockMs": reply.wall_clock_ms,
                        // `0` is not an instant: these say which zero it is.
                        "wallClockUnlimited": reply.wall_clock_ms == 0,
                        "toolTimeMs": reply.tool_time_ms,
                        "toolTimeUnlimited": reply.tool_time_ms == 0,
                        "workspaceMode": call.workspace_mode,
                        "note": "the child runs in parallel; poll task.list or wait for the result \
                                 to be folded back. You get a summary and references, not the \
                                 child's log. The time bounds are the numbers granted, not the \
                                 ones you asked for. When a bound is unlimited the child keeps \
                                 running while it makes progress: one tool call that goes quiet \
                                 for 5 minutes is still stopped, and a stated total is always \
                                 enforced.",
                    }))
                    .unwrap_or_default();
                    let summary = if queued {
                        format!(
                            "child {} is queued: every slot is busy. It starts by itself when one \
                             frees, in the order the jobs were asked for; nothing is reserved for \
                             it yet",
                            reply.task_id
                        )
                    } else {
                        let wall = if reply.wall_clock_ms == 0 {
                            "no total wall clock".to_string()
                        } else {
                            format!("{} ms wall clock", reply.wall_clock_ms)
                        };
                        let tool = if reply.tool_time_ms == 0 {
                            "tool time bounded per call by no progress".to_string()
                        } else {
                            format!("{} ms tool time", reply.tool_time_ms)
                        };
                        format!(
                            "child {} is {} ({} request(s) reserved, {wall}, {tool})",
                            reply.task_id, reply.status, reply.granted_requests,
                        )
                    };
                    let mut execution = ToolExecution::succeeded(summary, body);
                    execution.side_effect_started = true;
                    execution.details = Some(json!({
                        "taskId": reply.task_id,
                        "roleId": reply.role_id,
                        "started": !queued,
                        "queued": queued,
                        "detached": call.detach,
                    }));
                    execution
                }
                Err(reason) => {
                    // A refusal is an answer, not an exception: the model has to be able to read
                    // why (limit, depth, budget) and choose a different plan.
                    let mut execution =
                        ToolExecution::not_started(ErrorClass::PermissionDenied, reason.clone());
                    execution.output = Some(
                        serde_json::to_vec_pretty(&json!({
                            "status": "refused",
                            "reason": reason,
                        }))
                        .unwrap_or_default(),
                    );
                    execution
                }
            }
        })
    }
}

impl TaskSpawn {
    /// Start a batch and answer per item, in input order.
    ///
    /// Two possible answers, and the difference matters to the model reading it:
    ///
    /// * `refusal` set, no `items` — the call was refused **before any side effect** (duplicate
    ///   role+task, a role that is not ready, a write conflict, the cap with nothing running);
    /// * `items` with one entry per input — each `started` with its task id, or `not_started`
    ///   with the reason. A partly-started batch is a real outcome, not an error: the children
    ///   that did start are running and their ids are the only way to reach them.
    async fn batch_execution(&self, batch: TaskBatchCall) -> ToolExecution {
        let detached: Vec<bool> = batch.items.iter().map(|item| item.call.detach).collect();
        match self.control.spawn_batch(batch).await {
            Ok(reply) => {
                if let Some(refusal) = reply.refusal.clone() {
                    let mut execution = ToolExecution::not_started(
                        ErrorClass::PermissionDenied,
                        format!("the batch was refused: {refusal}"),
                    );
                    execution.output = Some(
                        serde_json::to_vec_pretty(&json!({
                            "kind": "batch",
                            "status": "refused",
                            "reason": refusal,
                            "started": 0,
                            "items": [],
                        }))
                        .unwrap_or_default(),
                    );
                    return execution;
                }
                let started = reply.items.iter().filter(|item| item.started).count();
                let queued = reply.items.iter().filter(|item| item.queued).count();
                let entries: Vec<Value> = reply
                    .items
                    .iter()
                    .map(|item| {
                        json!({
                            "index": item.index,
                            "roleId": item.role_id,
                            "started": item.started,
                            "queued": item.queued,
                            "taskId": item.task_id,
                            // `not_started` always carries the reason; a started or queued item
                            // never does.
                            "error": item.error,
                        })
                    })
                    .collect();
                let status = if started == entries.len() {
                    "running"
                } else if started + queued == entries.len() {
                    // Everything was accepted; part of it is waiting for a slot.
                    "queued"
                } else {
                    "partial"
                };
                let body = serde_json::to_vec_pretty(&json!({
                    "kind": "batch",
                    "status": status,
                    "started": started,
                    "queued": queued,
                    "total": entries.len(),
                    "items": entries,
                    "note": "items are in the order you wrote them. `started:false` is not a silent skip: `error` says why that one did not start. Poll task.list for the ones that did; you get their summaries and references, not their logs.",
                }))
                .unwrap_or_default();
                let summary = if started == reply.items.len() {
                    format!("{started} children are running")
                } else if started + queued == reply.items.len() {
                    format!(
                        "{started} children are running and {queued} are queued for a free slot (they start in the order you asked)"
                    )
                } else {
                    format!(
                        "{started} of {} children started; the rest say why they did not",
                        reply.items.len()
                    )
                };
                let mut execution = ToolExecution::succeeded(summary, body);
                execution.side_effect_started = started > 0;
                execution.details = Some(json!({
                    "items": reply.items.iter().enumerate().map(|(index, item)| json!({
                        "taskId": item.task_id,
                        "roleId": item.role_id,
                        "started": item.started,
                        "queued": item.queued,
                        "detached": detached.get(index).copied().unwrap_or(false),
                    })).collect::<Vec<_>>(),
                }));
                execution
            }
            // The port itself refused (no batch support, or a service-level error). Nothing
            // started, so this is `not_started` — and the reason travels verbatim.
            Err(reason) => {
                let mut execution =
                    ToolExecution::not_started(ErrorClass::PermissionDenied, reason.clone());
                execution.output = Some(
                    serde_json::to_vec_pretty(&json!({
                        "kind": "batch",
                        "status": "refused",
                        "reason": reason,
                        "items": [],
                    }))
                    .unwrap_or_default(),
                );
                execution
            }
        }
    }
}

// ---------------------------------------------------------------------------
// task.list
// ---------------------------------------------------------------------------

pub struct TaskList {
    control: Arc<dyn TaskControl>,
}

impl TaskList {
    pub fn new(control: Arc<dyn TaskControl>) -> TaskList {
        TaskList { control }
    }
}

impl Tool for TaskList {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: LIST_TOOL.to_string(),
            implementation_version: LIST_VERSION.to_string(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: 10_000,
            max_output_bytes: ANSWER_BYTES,
            approval_requirement: ApprovalRequirement::None,
            description: "List this turn's child tasks: id, phase (running/settled/unknown), \
                          requests spent, finished summaries. Check what is still running \
                          before answering."
                .to_string(),
            parameters: json!({"type": "object", "properties": {}}),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            observation(ctx, LIST_TOOL),
            None,
        )
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        _prepared: &'a PreparedCall,
        ctx: ToolContext,
        _cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            let parent_turn_id = ctx.identity.turn_id.clone().unwrap_or_else(|| {
                format!("{}/{}", ctx.identity.session_id, ctx.identity.branch_id)
            });
            let value = self.control.list(&parent_turn_id);
            let children = value
                .get("children")
                .and_then(Value::as_array)
                .map(|rows| rows.len())
                .unwrap_or(0);
            let running = value
                .get("children")
                .and_then(Value::as_array)
                .map(|rows| {
                    rows.iter()
                        .filter(|row| {
                            matches!(
                                row.get("phase").and_then(Value::as_str),
                                Some("running") | Some("spawned")
                            )
                        })
                        .count()
                })
                .unwrap_or(0);
            let body = serde_json::to_vec_pretty(&value).unwrap_or_default();
            let mut execution = ToolExecution::succeeded(
                format!("{children} child task(s), {running} still running"),
                body,
            );
            execution.side_effect_started = false;
            execution
        })
    }
}

// ---------------------------------------------------------------------------
// task.read
// ---------------------------------------------------------------------------

pub struct TaskRead {
    control: Arc<dyn TaskControl>,
}

impl TaskRead {
    pub fn new(control: Arc<dyn TaskControl>) -> TaskRead {
        TaskRead { control }
    }
}

impl Tool for TaskRead {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: READ_TOOL.to_string(),
            implementation_version: READ_VERSION.to_string(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: 10_000,
            max_output_bytes: ANSWER_BYTES,
            approval_requirement: ApprovalRequirement::None,
            description:
                "Read one child task's result: summary, `resultRef`, artifacts, changed paths, \
                          whether its verifier ran. Accepts `taskId` (newest revision visible on \
                          this branch), `taskId`+`revision`, or the `resultRef` from a result \
                          line. A child's verification is not your proof — verify merged work."
                    .to_string(),
            parameters: json!({
                "type": "object",
                "anyOf": [
                    {"required": ["taskId"]},
                    {"required": ["resultRef"]}
                ],
                "properties": {
                    "taskId": {"type": "string", "description": "id from task.spawn"},
                    "revision": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "exact result revision (run number) to read"
                    },
                    "resultRef": {
                        "type": "string",
                        "description": "reference printed on a result line, `task-result://<taskId>/<revision>`"
                    }
                }
            }),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        parse_read_arguments(arguments)?;
        build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            observation(ctx, READ_TOOL),
            None,
        )
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        _cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            let request = match parse_read_arguments(&prepared.arguments) {
                Ok(request) => request,
                Err(error) => return ToolExecution::not_started(error.class, error.message),
            };
            let task_id = request.task_id.clone();
            match self.control.read_in_scope(&request, &ctx.identity) {
                Ok(value) => {
                    let status = value
                        .get("status")
                        .and_then(Value::as_str)
                        .unwrap_or("unknown")
                        .to_string();
                    let body = serde_json::to_vec_pretty(&value).unwrap_or_default();
                    let mut execution =
                        ToolExecution::succeeded(format!("task {task_id}: {status}"), body);
                    execution.side_effect_started = false;
                    execution
                }
                Err(reason) => ToolExecution::not_started(ErrorClass::NotFound, reason),
            }
        })
    }
}

// ---------------------------------------------------------------------------
// task.resume
// ---------------------------------------------------------------------------

pub struct TaskResume {
    control: Arc<dyn TaskControl>,
}

impl TaskResume {
    pub fn new(control: Arc<dyn TaskControl>) -> TaskResume {
        TaskResume { control }
    }
}

impl Tool for TaskResume {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: RESUME_TOOL.to_string(),
            implementation_version: RESUME_VERSION.to_string(),
            effect_class: EffectClass::Execute,
            risk_level: RiskLevel::Medium,
            read_only: false,
            concurrent_safe: true,
            timeout_ms: 30_000,
            max_output_bytes: ANSWER_BYTES,
            approval_requirement: ApprovalRequirement::None,
            description: "Continue a finished/cancelled child task on **its own** session, role, \
                          model, budget — it remembers; `prompt` says next. Running/queued child \
                          can't resume (would run one job twice); `unknown` outcome can't \
                          resume: side effects unproven. Busy slots **queue** the resume like \
                          any start, keeping original identity; later role/model changes don't \
                          alter what it runs."
                .to_string(),
            parameters: json!({
                "type": "object",
                "required": ["taskId", "prompt"],
                "properties": {
                    "taskId": {
                        "type": "string",
                        "description": "id from task.spawn or this call."
                    },
                    "prompt": {
                        "type": "string",
                        "description": "What next, in your words; child keeps its conversation."
                    }
                }
            }),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        resume_call(arguments, ctx)?;
        build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            observation(ctx, RESUME_TOOL),
            None,
        )
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "cancelled before start");
            }
            let call = match resume_call(&prepared.arguments, &ctx) {
                Ok(call) => call,
                Err(error) => return ToolExecution::not_started(error.class, error.message),
            };
            match self.control.resume(call).await {
                Ok(reply) => {
                    let body = serde_json::to_vec_pretty(&json!({
                        "taskId": reply.task_id,
                        "status": reply.status,
                        "queued": reply.queued,
                        "childSessionId": reply.child_session_id,
                        "note": "it continues the same child: same session, same role/model \
                                 snapshot, same budget. Poll task.list for its next result.",
                    }))
                    .unwrap_or_default();
                    let summary = if reply.queued {
                        format!(
                            "child {} will continue as soon as a slot frees (queued)",
                            reply.task_id
                        )
                    } else {
                        format!("child {} is continuing on its own session", reply.task_id)
                    };
                    let mut execution = ToolExecution::succeeded(summary, body);
                    execution.side_effect_started = true;
                    execution
                }
                Err(reason) => {
                    let mut execution =
                        ToolExecution::not_started(ErrorClass::PermissionDenied, reason.clone());
                    execution.output = Some(
                        serde_json::to_vec_pretty(&json!({
                            "status": "refused",
                            "reason": reason,
                        }))
                        .unwrap_or_default(),
                    );
                    execution
                }
            }
        })
    }
}

/// The `task.resume` arguments, parsed once.
pub fn resume_call(arguments: &Value, ctx: &ToolContext) -> Result<TaskResumeCall, ToolError> {
    // The same refusal a spawn makes: a resume continues **this** child, so naming a model or a
    // role here would be "start a different one" wearing a resume's clothes.
    refuse_model_arguments(arguments)?;
    for forbidden in ["roleId", "task"] {
        if arguments.get(forbidden).is_some() {
            return Err(ToolError::invalid_input(format!(
                "`{forbidden}` is not a resume argument: a resume continues the child you name \
                 (`taskId`) on the identity it was accepted with. To run a different job, use \
                 task.spawn"
            )));
        }
    }
    let task_id = string_argument(arguments, "taskId")
        .map(|text| text.trim().to_string())
        .filter(|text| !text.is_empty())
        .ok_or_else(|| {
            ToolError::invalid_input("`taskId` is required: it is the id task.spawn answered with")
        })?;
    let prompt = string_argument(arguments, "prompt").unwrap_or_default();
    if prompt.trim().is_empty() {
        return Err(ToolError::invalid_input(
            "`prompt` is what you want the child to do next; it cannot be empty",
        ));
    }
    if prompt.chars().count() > MAX_INSTRUCTION_CHARS {
        return Err(ToolError::invalid_input(format!(
            "`prompt` is longer than {MAX_INSTRUCTION_CHARS} characters; the child keeps its own \
             conversation — point it at a file instead of pasting one"
        )));
    }
    Ok(TaskResumeCall {
        parent_turn_id: ctx
            .identity
            .turn_id
            .clone()
            .unwrap_or_else(|| format!("{}/{}", ctx.identity.session_id, ctx.identity.branch_id)),
        parent_session_id: ctx.identity.session_id.clone(),
        task_id,
        prompt,
    })
}

// ---------------------------------------------------------------------------
// task.cancel
// ---------------------------------------------------------------------------

pub struct TaskCancel {
    control: Arc<dyn TaskControl>,
}

impl TaskCancel {
    pub fn new(control: Arc<dyn TaskControl>) -> TaskCancel {
        TaskCancel { control }
    }
}

impl Tool for TaskCancel {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: CANCEL_TOOL.to_string(),
            implementation_version: CANCEL_VERSION.to_string(),
            effect_class: EffectClass::Execute,
            risk_level: RiskLevel::Medium,
            read_only: false,
            concurrent_safe: true,
            timeout_ms: 30_000,
            max_output_bytes: ANSWER_BYTES,
            approval_requirement: ApprovalRequirement::None,
            description: "Cancel one child task. Answer says whether cancellation was requested \
                          and whether child stopped — `requested` alone isn't `stopped`; one \
                          that can't prove stopping is reported still running."
                .to_string(),
            parameters: json!({
                "type": "object",
                "required": ["taskId"],
                "properties": {
                    "taskId": {"type": "string", "description": "The id to cancel"}
                }
            }),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        task_id_argument(arguments)?;
        build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            observation(ctx, CANCEL_TOOL),
            None,
        )
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        _ctx: ToolContext,
        _cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            let task_id = match task_id_argument(&prepared.arguments) {
                Ok(id) => id,
                Err(error) => return ToolExecution::not_started(error.class, error.message),
            };
            match self.control.cancel(&task_id) {
                Ok(value) => {
                    let body = serde_json::to_vec_pretty(&value).unwrap_or_default();
                    let mut execution = ToolExecution::succeeded(
                        format!("task {task_id}: cancellation requested"),
                        body,
                    );
                    execution.side_effect_started = false;
                    execution
                }
                Err(reason) => ToolExecution::not_started(ErrorClass::NotFound, reason),
            }
        })
    }
}

// ---------------------------------------------------------------------------
// task.send
// ---------------------------------------------------------------------------

/// The `task.send` arguments, parsed once.
pub fn send_call(arguments: &Value, ctx: &ToolContext) -> Result<TaskSendCall, ToolError> {
    let task_id = string_argument(arguments, "taskId")
        .map(|text| text.trim().to_string())
        .filter(|text| !text.is_empty())
        .ok_or_else(|| {
            ToolError::invalid_input("`taskId` is required: it is the running child you address")
        })?;
    let message = string_argument(arguments, "message").unwrap_or_default();
    if message.trim().is_empty() {
        return Err(ToolError::invalid_input(
            "`message` is the work guidance for the child; it cannot be empty",
        ));
    }
    if message.chars().count() > MAX_GUIDANCE_CHARS {
        return Err(ToolError::invalid_input(format!(
            "`message` is longer than {MAX_GUIDANCE_CHARS} characters; point the child at a file \
             instead of pasting one"
        )));
    }
    let run_generation =
        match arguments
            .get("runGeneration")
            .or_else(|| arguments.get("generation"))
        {
            None | Some(Value::Null) => None,
            Some(value) => match value.as_u64() {
                Some(generation) if generation >= 1 => Some(generation),
                _ => return Err(ToolError::invalid_input(
                    "`runGeneration` is the positive run number of the child you are addressing",
                )),
            },
        };
    Ok(TaskSendCall {
        parent_turn_id: ctx
            .identity
            .turn_id
            .clone()
            .unwrap_or_else(|| format!("{}/{}", ctx.identity.session_id, ctx.identity.branch_id)),
        identity: ctx.identity.clone(),
        task_id,
        message,
        run_generation,
        operation_id: ctx.identity.operation_id.clone(),
    })
}

pub struct TaskSend {
    control: Arc<dyn TaskControl>,
}

impl TaskSend {
    pub fn new(control: Arc<dyn TaskControl>) -> TaskSend {
        TaskSend { control }
    }
}

impl Tool for TaskSend {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: SEND_TOOL.to_string(),
            implementation_version: SEND_VERSION.to_string(),
            effect_class: EffectClass::Execute,
            risk_level: RiskLevel::Low,
            read_only: false,
            concurrent_safe: true,
            timeout_ms: 30_000,
            max_output_bytes: ANSWER_BYTES,
            approval_requirement: ApprovalRequirement::None,
            description: "Send work guidance to one currently running child task. The guidance \
                          is stored as coordinator/integration fact and becomes visible at the \
                          child's next safe model boundary; it is not a user message or user \
                          authorization. A child that already settled/queued, or a stale run \
                          generation, is refused explicitly."
                .to_string(),
            parameters: json!({
                "type": "object",
                "required": ["taskId", "message"],
                "properties": {
                    "taskId": {"type": "string", "description": "id of the running child"},
                    "message": {"type": "string", "description": "work guidance for the child"},
                    "runGeneration": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "optional exact run generation; stale values are refused"
                    }
                }
            }),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        send_call(arguments, ctx)?;
        build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            observation(ctx, SEND_TOOL),
            None,
        )
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "cancelled before start");
            }
            let call = match send_call(&prepared.arguments, &ctx) {
                Ok(call) => call,
                Err(error) => return ToolExecution::not_started(error.class, error.message),
            };
            match self.control.send(call).await {
                Ok(reply) => {
                    let body = json!({
                        "taskId": reply.task_id,
                        "messageId": reply.message_id,
                        "runGeneration": reply.run_generation,
                        "receipt": reply.receipt,
                        "sourceKind": "integration",
                        "source": "coordinator",
                    });
                    message_execution(
                        reply.delivery,
                        &reply.detail,
                        format!(
                            "guidance for child {} (run {})",
                            reply.task_id, reply.run_generation
                        ),
                        body,
                    )
                }
                Err(reason) => refusal_execution("guidance", reason),
            }
        })
    }
}

// ---------------------------------------------------------------------------
// task.respond
// ---------------------------------------------------------------------------

fn derive_summary(message: &str) -> String {
    let line = message
        .lines()
        .map(str::trim)
        .find(|line| !line.is_empty())
        .unwrap_or("response");
    let summary: String = line.chars().take(MAX_RESPONSE_SUMMARY_CHARS).collect();
    if summary.trim().is_empty() {
        "response".to_string()
    } else {
        summary
    }
}

/// The `task.respond` arguments, parsed once.
pub fn respond_call(arguments: &Value, ctx: &ToolContext) -> Result<TaskRespondCall, ToolError> {
    let raw_kind = arguments
        .get("kind")
        .or_else(|| arguments.get("responseKind"))
        .or_else(|| arguments.get("type"))
        .and_then(Value::as_str)
        .unwrap_or_default()
        .trim()
        .to_ascii_lowercase();
    let kind = match raw_kind.as_str() {
        "finding" => "finding",
        "blocker" => "blocker",
        "progress" => "progress",
        _ => {
            return Err(ToolError::invalid_input(
                "`kind` must be one of `finding`, `blocker` or `progress`",
            ))
        }
    };
    let message = string_argument(arguments, "message").unwrap_or_default();
    if message.trim().is_empty() {
        return Err(ToolError::invalid_input(
            "`message` is the structured message for the coordinator; it cannot be empty",
        ));
    }
    if message.chars().count() > MAX_RESPONSE_MESSAGE_CHARS {
        return Err(ToolError::invalid_input(format!(
            "`message` is longer than {MAX_RESPONSE_MESSAGE_CHARS} characters; point the \
             coordinator at a file or result reference instead"
        )));
    }
    let summary = match arguments.get("summary") {
        None | Some(Value::Null) => derive_summary(&message),
        Some(Value::String(text)) if text.trim().is_empty() => derive_summary(&message),
        Some(Value::String(text)) => {
            let trimmed = text.trim().to_string();
            if trimmed.chars().count() > MAX_RESPONSE_SUMMARY_CHARS {
                return Err(ToolError::invalid_input(format!(
                    "`summary` is at most {MAX_RESPONSE_SUMMARY_CHARS} characters; put the \
                     detail in `message`"
                )));
            }
            trimmed
        }
        Some(_) => {
            return Err(ToolError::invalid_input(
                "`summary` must be a one-line string",
            ))
        }
    };
    Ok(TaskRespondCall {
        kind: kind.to_string(),
        summary,
        message,
        identity: ctx.identity.clone(),
        operation_id: ctx.identity.operation_id.clone(),
    })
}

pub struct TaskRespond {
    control: Arc<dyn TaskRespondControl>,
}

impl TaskRespond {
    pub fn new(control: Arc<dyn TaskRespondControl>) -> TaskRespond {
        TaskRespond { control }
    }
}

impl Tool for TaskRespond {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: RESPOND_TOOL.to_string(),
            implementation_version: RESPOND_VERSION.to_string(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: 10_000,
            max_output_bytes: ANSWER_BYTES,
            approval_requirement: ApprovalRequirement::None,
            description: "Send a structured message to the coordinator of your task: `finding` \
                          (something discovered), `blocker` (work cannot proceed without a \
                          decision) or `progress` (a notable step). This is a message, not your \
                          final task result; the coordinator reads it on the next request and \
                          a blocker/finding can wake its wait."
                .to_string(),
            parameters: json!({
                "type": "object",
                "required": ["kind", "message"],
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": ["finding", "blocker", "progress"]
                    },
                    "summary": {
                        "type": "string",
                        "maxLength": MAX_RESPONSE_SUMMARY_CHARS,
                        "description": "one-line summary; derived from message when omitted"
                    },
                    "message": {"type": "string", "description": "the structured message"}
                }
            }),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        respond_call(arguments, ctx)?;
        build_prepared(
            &self.descriptor(),
            operation_id(ctx)?,
            arguments,
            observation(ctx, RESPOND_TOOL),
            None,
        )
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return ToolExecution::not_started(ErrorClass::Cancelled, "cancelled before start");
            }
            let call = match respond_call(&prepared.arguments, &ctx) {
                Ok(call) => call,
                Err(error) => return ToolExecution::not_started(error.class, error.message),
            };
            match self.control.respond(call) {
                Ok(reply) => {
                    let body = json!({
                        "taskId": reply.task_id,
                        "responseId": reply.response_id,
                        "responseKind": reply.response_kind,
                        "runGeneration": reply.run_generation,
                        "receipt": reply.receipt,
                        "sourceKind": "integration",
                        "source": "subagent",
                    });
                    message_execution(
                        reply.delivery,
                        &reply.detail,
                        format!(
                            "{} message for the coordinator of {} (run {})",
                            reply.response_kind, reply.task_id, reply.run_generation
                        ),
                        body,
                    )
                }
                Err(reason) => refusal_execution("the response", reason),
            }
        })
    }
}

/// Registers the task tools offered to a parent turn. Called only when the deployment has a task
/// service, so a build with subtasks off offers no `task.*` at all.
pub fn register_tools(
    registry: &mut pet_kernel::ports::ToolRegistry,
    control: Arc<dyn TaskControl>,
) {
    registry
        .register(Arc::new(TaskSpawn::new(Arc::clone(&control))))
        .register(Arc::new(TaskList::new(Arc::clone(&control))))
        .register(Arc::new(TaskRead::new(Arc::clone(&control))))
        .register(Arc::new(TaskCancel::new(Arc::clone(&control))))
        .register(Arc::new(TaskResume::new(Arc::clone(&control))))
        .register(Arc::new(TaskSend::new(Arc::clone(&control))))
        .register(Arc::new(crate::task_merge::TaskMerge(control)));
}

/// Registers the one child-facing task tool: `task.respond`. The child table never gets the
/// parent's scheduling tools (`task.spawn`/`task.send`/...), so recursion stays structural.
pub fn register_child_tools(
    registry: &mut pet_kernel::ports::ToolRegistry,
    control: Arc<dyn TaskRespondControl>,
) {
    registry.register(Arc::new(TaskRespond::new(control)));
}

/// The names this module registers. Kept as data so a snapshot test can assert the tool table
/// without spellings drifting apart.
pub const TOOL_NAMES: &[&str] = &[
    SPAWN_TOOL,
    LIST_TOOL,
    READ_TOOL,
    CANCEL_TOOL,
    RESUME_TOOL,
    SEND_TOOL,
    "task.merge",
];

#[cfg(test)]
mod tests {
    /// A tool that tells the model about a setting must be telling it about **this** build.
    ///
    /// `task.spawn` used to say "your advanced setting allows 1–4", which named a screen the
    /// product does not have: the cap is `harness.execution.taskChildren`, enforced by the
    /// service, and no panel draws it yet. The description states the cap and that a refusal
    /// carries the numbers; it must not point at a control nobody built.
    #[test]
    fn the_spawn_description_does_not_promise_a_settings_screen() {
        let text = description_text();
        assert!(
            !text.contains("advanced setting"),
            "no settings screen exists for this number: {text}"
        );
        assert!(text.contains("taskChildren"), "{text}");
        // The cap's real behaviour, both halves of it: a full pool **queues** the child, and
        // only a deployment that allows no children refuses. A model that believes a full pool
        // refuses will retry the spawn instead of reading the queue's own answer.
        assert!(
            text.contains("queued"),
            "the model has to know a full pool queues rather than refuses: {text}"
        );
        assert!(
            text.contains("refuses the call"),
            "and that a deployment with no children at all refuses: {text}"
        );
    }

    /// The refusal a model reads names the real numbers, and no screen either.
    #[test]
    fn the_parallel_refusal_states_the_numbers_it_enforces() {
        let text = pet_harness_refusal_text();
        assert!(!text.contains("advanced setting"), "{text}");
        assert!(text.contains("{running}"), "{text}");
        assert!(text.contains("{max}"), "{text}");
    }

    /// The descriptor's own text, without building a tool (it needs a live control otherwise).
    fn description_text() -> String {
        let source = include_str!("tasks.rs");
        let start = source
            .find("description: \"Start a child task")
            .expect("the spawn description");
        let end = source[start..]
            .find(".to_string(),")
            .expect("the end of the spawn description");
        source[start..start + end].to_string()
    }

    /// The wording `pet-harness` uses when the cap is reached, read from its source.
    ///
    /// A test that imported the message would need a service and a store; the property under
    /// test is the sentence, so the sentence is what is read — and `pet-harness` has its own
    /// test for the behaviour (`task_foundation::task_children_*`).
    fn pet_harness_refusal_text() -> String {
        let path = concat!(
            env!("CARGO_MANIFEST_DIR"),
            "/../pet-harness/src/tasks/service.rs"
        );
        std::fs::read_to_string(path).expect("the service source")
    }
}
