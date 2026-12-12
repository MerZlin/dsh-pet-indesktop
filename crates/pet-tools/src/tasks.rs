//! `task.spawn` / `task.list` / `task.read` / `task.cancel`: the model-visible contract of D6.
//!
//! The four tools are thin on purpose. They parse the model's call, hand it to a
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

use pet_kernel::event::{EffectClass, RiskLevel, TargetKind, VersionState};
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

pub const SPAWN_VERSION: &str = "task.spawn/1";
pub const LIST_VERSION: &str = "task.list/1";
pub const READ_VERSION: &str = "task.read/1";
pub const CANCEL_VERSION: &str = "task.cancel/1";
pub const RESUME_VERSION: &str = "task.resume/1";

const MAX_INSTRUCTION_CHARS: usize = 4_000;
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
    /// `roleId`: which configured fish-school role runs this child. `None` = the plain spawn
    /// this tool has always been; the service consults the school only when this is set.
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

/// The port the harness implements. Synchronous reads, asynchronous spawn (a child starts a turn).
pub trait TaskControl: Send + Sync {
    fn spawn(&self, call: TaskSpawnCall) -> BoxFut<'_, Result<TaskSpawnReply, String>>;
    fn prepare_merge<'a>(
        &'a self,
        _identity: &'a pet_kernel::Identity,
    ) -> BoxFut<'a, Result<Option<crate::task_merge::MergeProposal>, String>> {
        Box::pin(async { Ok(None) })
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
    fn list(&self, parent_turn_id: &str) -> Value;
    fn read(&self, task_id: &str) -> Result<Value, String>;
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
                "`{forbidden}` is not a spawn argument: a child's model comes from the role you name (`roleId`), and the role's model comes from the user's configuration. Pick a role instead of a model"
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
                "`tasks[{position}]` must be an object with at least `roleId` and `task`"
            ))
        })?;
        // The same parse a single spawn uses: it refuses `model`/`provider`, an empty `task`,
        // too many paths and a budget it cannot honour — one implementation, one set of words.
        let call = spawn_call(item, ctx).map_err(|error| {
            ToolError::invalid_input(format!("`tasks[{position}]`: {}", error.message))
        })?;
        let role_id = call.role_id.clone().ok_or_else(|| {
            ToolError::invalid_input(format!(
                "`tasks[{position}]` has no `roleId`: a batch is split across **roles**, and each job names the one that runs it"
            ))
        })?;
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
                return Err(ToolError::invalid_input(format!(
                    "`tasks[{position}]` repeats role `{role_id}` with the same job; two identical \n jobs on one role are one job — say what differs (or drop the second)"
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
    let writes: Vec<(usize, &TaskSpawnItem)> = items
        .iter()
        .enumerate()
        .filter(|(_, item)| item.call.workspace_mode_is_write())
        .collect();
    for (first, (first_index, first_item)) in writes.iter().enumerate() {
        for (second_index, second_item) in writes.iter().skip(first + 1) {
            for left in path_roots(&first_item.call.allowed_paths) {
                for right in path_roots(&second_item.call.allowed_paths) {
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
            Ok(self.control.prepare_merge(identity).await?.map(|plan| {
                pet_kernel::ports::ToolCallDraft {
                    call_index: 0,
                    tool_name: "task.merge".into(),
                    arguments: json!({"planDigest":plan.digest}),
                }
            }))
        })
    }

    fn descriptor(&self) -> ToolDescriptor {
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
            description: "Start a child task on one job and get an id back immediately; the child \
                          runs in parallel and reports a summary plus references when it is done. \
                          `workspaceMode: read_only` shares your files (the child must not write); \
                          `isolated_write` gives the child its own copy of the workspace, whose \
                          changes you then merge — a merge never overwrites your own version, it \
                          reports a conflict instead. `task` is the instruction; `allowedPaths` \
                          limits what the child may touch; `budget.modelRequests` is what you ask \
                          to spend (it comes out of your own turn's pool, and you may be granted \
                          less); `budget.wallClockMs` and `budget.toolSeconds` are optional stated \
                          bounds. `budget.wallClockMs` omitted does **not** mean no total when \
                          your own turn was explicitly given a wall clock: the child inherits \
                          that bound (the tighter of the two wins), because it cannot outlive \
                          the turn that owns it. With neither a child nor a turn bound, the \
                          child has no total wall clock and no cumulative tool time: it keeps \
                          working while it makes progress, while one tool call that goes quiet \
                          for 5 minutes is still stopped. A stated limit that runs out is \
                          reported as a failure with the dimension named. How many children may run at once is set by this deployment \
                          (`taskChildren`, 0–4). A spawn asked for when every slot is busy is \
                          **queued**: it gets a real task id, status `queued`, reserves no \
                          budget, and starts by itself in the order you asked as slots free — \
                          you do not have to retry it. A child \
                          cannot start another child. Only a deployment that allows no children \
                          at all (0) refuses the call. Only delegate when the work really \
                          splits: two children that would touch the same files will produce a \
                          conflict you have to resolve."
                .to_string(),
            parameters: json!({
                // Two shapes, and a schema has to say so: one child (`task`) or a batch
                // (`tasks`). `required` cannot express "one of these", so the rule is `anyOf`
                // and the parser refuses a call that satisfies neither.
                "anyOf": [{"required": ["task"]}, {"required": ["tasks"]}],
                "description": "Two shapes: one child (`task`, optionally with `roleId`), or a batch (`shared` + `tasks`: 2-4 children after `shards` is expanded, one shared goal written once).",
                "properties": {
                    "task": {
                        "type": "string",
                        "description": "The one job for the child, in your own words. It does not see this conversation. Omit it when you send `tasks`."
                    },
                    "shared": {
                        "type": "object",
                        "description": "A batch's brief, written once for every child: `goal` is what the whole batch must achieve, `constraints` are the limits that apply to all of them, `acceptance` is what makes the result done. Required when you send `tasks`.",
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
                        "description": "The batch's jobs, run in the order you write them: 2–4 **children**, counted after `shards` is expanded, so one item with `shards: 3` is a batch of three. Every item takes the same fields a single spawn takes (`roleId` is required) plus its own `constraints` / `acceptance`, which are added after the shared ones. Two items on one role with the same job are refused, and so are two `isolated_write` items whose paths overlap.",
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
                                    "description": "Run this job as 2–4 copies of one template instead of writing it out N times. Each copy gets its own child, its own task id and its own budget reservation, and each one's `task` text carries a `（k/N）` mark so you can tell the answers apart. The copies are the same role, the same paths and the same narrowing. The **expanded** total is still capped at 4 children per call, so `shards: 3` plus another item is allowed only when the other item has no shards. Leave it out for one copy; only `read_only` items may be sharded, because copies of an `isolated_write` item would claim the same files and conflict at merge time."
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
                                    "description": "Keep this job running after your answer: the turn neither waits for it nor cancels it, and its result reaches a later turn. Only while the fish school is on; it still takes a slot, still spends the pool, and a stop still stops it."
                                }
                            }
                        }
                    },
                    "workspaceMode": {
                        "type": "string",
                        "enum": ["read_only", "isolated_write"],
                        "description": "read_only shares your files and forbids writes (default); \
                                        isolated_write works on the child's own copy."
                    },
                    "allowedPaths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Paths the child may touch, relative to the workspace. A \
                                        child can only narrow your own reach."
                    },
                    "budget": {
                        "type": "object",
                        "properties": {
                            "modelRequests": {
                                "type": "integer",
                                "minimum": 1,
                                "description": "Model requests you are willing to spend on this \
                                                child, from your own turn's pool."
                            },
                            "wallClockMs": {
                                "type": "integer",
                                "minimum": 1000,
                                "description": "An optional total wall clock for this child, in \
                                                milliseconds. A stated value is enforced as stated \
                                                (there is no upper cap); the tighter of it and the \
                                                parent turn's own explicit wall clock wins. Omit it \
                                                and the child inherits the parent turn's explicit \
                                                wall clock when it has one; only when neither is \
                                                stated does the child have no total, and then it \
                                                keeps working while it makes progress. A stated \
                                                value that runs out is reported as failed, not as a \
                                                success."
                            },
                            "toolSeconds": {
                                "type": "integer",
                                "minimum": 1,
                                "description": "An optional cumulative tool-time allowance for \
                                                this child, in seconds. Omit it and there is no \
                                                total: each call is bounded only by no progress \
                                                (5 minutes without completing is stopped). A \
                                                stated value that runs out is stopped and the \
                                                result says so."
                            }
                        }
                    },
                    "deadlineMs": {
                        "type": "integer",
                        "minimum": 1000,
                        "description": "An absolute cap for this child in milliseconds. The \
                                        effective deadline is the tighter of this, \
                                        `budget.wallClockMs`, and the parent turn's own explicit \
                                        wall clock when it has one; you do not need it unless you \
                                        want the child to end sooner than its budget asks for."
                    }
                }
            }),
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
            description: "List this turn's child tasks: id, phase (running/settled/unknown), the \
                          requests each one has spent, and the summary of any that finished. Use \
                          it to see what is still running before you answer."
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
                "Read one child task's result: the summary, the `resultRef` you can point \
                          at, the artifacts it produced, the paths it changed and whether the \
                          child's own verifier ran. A child's verification is the child's; it is \
                          not your proof — verify the merged work yourself."
                    .to_string(),
            parameters: json!({
                "type": "object",
                "required": ["taskId"],
                "properties": {
                    "taskId": {"type": "string", "description": "The id `task.spawn` answered with"}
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
            let task_id = match task_id_argument(&prepared.arguments) {
                Ok(id) => id,
                Err(error) => return ToolExecution::not_started(error.class, error.message),
            };
            let _ = ctx;
            match self.control.read(&task_id) {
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
            description: "Continue a child task that has already finished (or was cancelled), \
                          on **its own** session, role, model and budget — it remembers what it \
                          did; `prompt` is what you want next. A child still running or queued \
                          cannot be resumed (that would run one job twice), and a child whose \
                          outcome is `unknown` cannot be resumed at all: the service cannot \
                          prove whether its side effects happened. If every slot is busy the \
                          resume is **queued** like any other start (status `queued`), and it \
                          keeps the child's original identity: renaming the role or pointing \
                          another model at it afterwards does not change what this child runs."
                .to_string(),
            parameters: json!({
                "type": "object",
                "required": ["taskId", "prompt"],
                "properties": {
                    "taskId": {
                        "type": "string",
                        "description": "The id `task.spawn` (or this call) answered with."
                    },
                    "prompt": {
                        "type": "string",
                        "description": "What to do next, in your own words. The child keeps its \
                                        own conversation, so it still knows what it already did."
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
            description: "Cancel one child task. The answer says whether it was requested and \
                          whether the child has actually stopped — `requested` alone is not \
                          `stopped`, and a child that cannot prove it stopped is reported as \
                          still running."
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

/// Registers the four task tools. Called only when the deployment has a task service, so a build
/// with subtasks off offers no `task.*` at all.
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
        .register(Arc::new(crate::task_merge::TaskMerge(control)));
}

/// The names this module registers. Kept as data so a snapshot test can assert the tool table
/// without spellings drifting apart.
pub const TOOL_NAMES: &[&str] = &[
    SPAWN_TOOL,
    LIST_TOOL,
    READ_TOOL,
    CANCEL_TOOL,
    RESUME_TOOL,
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
