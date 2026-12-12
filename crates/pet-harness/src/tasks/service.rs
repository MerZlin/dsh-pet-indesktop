//! The task service: the only place children are spawned, listed, read and cancelled (§16.3).
//!
//! The invariants this file owns, each of them checkable from outside:
//!
//! * **Bounded fan-out, one level deep.** At most `taskChildren` from the stored
//!   `harness.execution` document (0–4), else the launch value (default 2)
//!   children of one parent run at once, and a child cannot spawn at all: the depth is refused
//!   here *and* the child's own tool table has no `task.*` in it, so there are two independent
//!   reasons a second level does not exist.
//! * **One budget.** A spawn reserves from the parent's pool; every real model request is
//!   charged to that same [`BudgetPool`] instance (see [`crate::tasks::runner`]); an unused
//!   reservation goes back when the child settles or is cancelled.
//! * **Results are references, not transcripts.** What a parent gets is a summary, a
//!   `resultRef`, the artifact references and the change list. The child's log stays in the
//!   child's own session.
//! * **Cancellation is a sequence, not a flag.** Stop new dispatch → cancel the children's
//!   tokens → terminate the processes they registered → drain their results → *then* report
//!   quiescence. `quiescent: true` is only produced when every one of those steps finished; a
//!   child that ignores its token makes it `false`.
//! * **A restart never re-runs a child.** A child left in `spawned`/`running` by a dead process
//!   is `unknown` — its side effects may or may not have happened — and one left `queued` is
//!   `settled` with a `cancelled` "never started" result. [`TaskService::reconcile_after_restart`]
//!   settles them once at startup (from [`crate::Harness::open`], after the store lease is held,
//!   which is what makes that process the owner) instead of resuming anything. Liveness is decided
//!   by the store's process-local registry, not by "does this service hold the child": a second
//!   service on the same store holds nothing and would otherwise settle the first one's live work.

use std::collections::{BTreeMap, BTreeSet, VecDeque};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde::{Deserialize, Serialize};

use pet_kernel::ports::BoxFut;
use pet_kernel::CancelToken;
use pet_store::{Store, StoreError, TaskChildRow, TaskResultRow};

use crate::tasks::budget::{BudgetError, BudgetPool, RequestBound, SpendLedger};
use crate::tasks::merge::{
    check_merge_owner, check_owner_any, merge_path, merge_proposal_of, merge_sha, recheck_frozen,
    recheck_rebuilt, roll_back_merge, FrozenMerge, MergeWrite,
};
use crate::tasks::model::{
    child_workspace, diff_snapshots, file_shas, namespaced_child_id, snapshot_tree, tree_digest,
    ArtifactRef, BatchItemOutcome, BatchOutcome, BatchRequest, ChangedPath, ChildBrief,
    ChildLimits, ChildPhase, ChildState, ExecSnapshot, ResultKind, SpawnRequest, TaskBudget,
    TaskEvent, TaskEventKind, TaskId, TaskIdentity, TaskResult, VerificationState, WorkspaceMode,
    CANCEL_REASON_DEADLINE, CANCEL_REASON_TOOL_TIME, MAX_DELEGATION_DEPTH, MAX_PARALLEL_CHILDREN,
};

/// How long a per-child stop waits for the child to settle itself before the service records
/// what it can prove instead.
///
/// The same bound a parent stop uses, for the same reason: the runner that ignores its cancel
/// token is the same runner, and a stop that never returns is worse than a stop that admits it
/// could not confirm anything.
pub const SUBTASK_CANCEL_DRAIN: Duration = Duration::from_secs(20);

/// What one child cancel did, as the product reads it.
///
/// `accepted` + `reason` is the decision; the rest is what the service could prove afterwards.
/// `settled`/`drained`/`quiescent` are three different questions on purpose — "it has a terminal
/// record", "the runner confirmed within the bound", and "nothing of it is still running" — and
/// collapsing them is how a stop ends up reported as done while a process is still alive.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ChildCancelOutcome {
    pub task_id: TaskId,
    pub parent_turn_id: String,
    pub accepted: bool,
    /// `cancel_requested` (accepted), `already_settled` or `unknown_task` (refused).
    pub reason: String,
    pub phase_before: String,
    pub phase: String,
    pub cancel_requested: bool,
    pub settled: bool,
    pub drained: bool,
    pub quiescent: bool,
    pub processes_still_running: Vec<String>,
    pub note: String,
}

/// How many children may run at once, and how much the parent and its children may spend
/// together.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct TaskConfig {
    max_children: usize,
}

impl TaskConfig {
    /// `max_children` is clamped to `0..=4`. `0` is the explicit "subtasks are off" setting: the
    /// tools leave the table rather than staying there and always refusing.
    pub fn new(max_children: usize) -> TaskConfig {
        TaskConfig {
            max_children: max_children.min(MAX_PARALLEL_CHILDREN),
        }
    }

    pub fn default_for() -> TaskConfig {
        TaskConfig::new(crate::tasks::model::DEFAULT_PARALLEL_CHILDREN)
    }

    pub fn max_children(&self) -> usize {
        self.max_children
    }

    pub fn is_off(&self) -> bool {
        self.max_children == 0
    }
}

/// Who is asking. The service never derives this from the model's arguments: the parent's turn
/// and session are the host's statement, and so is the scope it may hand down.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ParentScope {
    pub parent_turn_id: String,
    pub parent_session_id: String,
    /// 0 for a turn, 1 for a child (which may therefore not spawn again).
    pub depth: usize,
    pub workspace_root: PathBuf,
    /// The roots the parent may hand to a child. Empty means "the workspace root, unstated".
    pub parent_scope_roots: Vec<String>,
    pub request_bound: RequestBound,
}

impl ParentScope {
    pub fn turn(
        parent_turn_id: impl Into<String>,
        parent_session_id: impl Into<String>,
        workspace_root: impl Into<PathBuf>,
        pool_requests: u64,
    ) -> ParentScope {
        ParentScope {
            parent_turn_id: parent_turn_id.into(),
            parent_session_id: parent_session_id.into(),
            depth: 0,
            workspace_root: workspace_root.into(),
            parent_scope_roots: Vec::new(),
            request_bound: RequestBound::Exact(pool_requests),
        }
    }

    /// The same scope as a child would see it: one level deeper, and that is as deep as it goes.
    pub fn as_child(&self, child_session_id: impl Into<String>) -> ParentScope {
        ParentScope {
            parent_turn_id: self.parent_turn_id.clone(),
            parent_session_id: child_session_id.into(),
            depth: self.depth + 1,
            workspace_root: self.workspace_root.clone(),
            parent_scope_roots: self.parent_scope_roots.clone(),
            request_bound: self.request_bound,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum TaskError {
    SubtasksOff,
    DepthExhausted {
        depth: usize,
        max: usize,
    },
    TooManyChildren {
        running: usize,
        max: usize,
    },
    Budget(BudgetError),
    PathOutsideParentScope {
        path: String,
        allowed: Vec<String>,
    },
    UnknownTask(TaskId),
    /// The child exists, but this caller is not its parent turn. Never a wildcard: a child has
    /// exactly one parent turn and one parent session.
    NotYourChild {
        task_id: TaskId,
        parent_turn_id: String,
    },
    ParentCancelled {
        parent_turn_id: String,
    },
    /// A spawn was attempted for a turn that has already reached its terminal.
    ///
    /// Distinct from [`TaskError::ParentCancelled`] because the two are different facts: a
    /// cancelled turn was stopped by the user, a finished one delivered. A finished turn still
    /// admits the detached children it already queued, but a **new** child is work nobody asked
    /// for and is refused here.
    ParentFinished {
        parent_turn_id: String,
    },
    BackgroundNotAuthorized {
        tasks: Vec<TaskId>,
    },
    EmptyInstruction,
    /// `task.resume` was asked about a child that cannot be continued (F3 Task 2).
    ///
    /// One variant for every reason — still running or queued, `unknown` (the service cannot
    /// prove whether its side effects happened), or a child this process no longer holds after a
    /// restart — because all of them are answered the same way: **refused, with the reason**, and
    /// nothing is started.
    NotResumable {
        task_id: TaskId,
        reason: String,
    },
    /// The parent named a fish-school role that cannot spawn a child right now (F2).
    ///
    /// One variant carries every reason (school off / unknown / disabled / no model / model not
    /// in the directory) because all five are answered the same way: **refused before any side
    /// effect**, with a sentence saying what would make it spawnable. A model that is told
    /// "refused" without "why" retries blindly, and the user never learns what to configure.
    RoleNotAvailable {
        role_id: String,
        reason: String,
    },
    /// The role itself is fine, but the child it asks for cannot be built from the directory
    /// (the model's facts declare no window, the connection's key is missing, the adapter
    /// refuses the endpoint). Also **before any side effect**: a child that could not be built
    /// must not leave a task id, a reservation or a row behind.
    RoleUnbuildable {
        role_id: String,
        reason: String,
    },
    /// A spawn asked to **detach** while nothing authorizes background work (F3B Task C1).
    ///
    /// The authorization is the user opening the fish school (§14.1: "用户开启鱼群即允许主脑在
    /// 当前任务内派遣后台角色"): there is no per-spawn confirmation, and there is no detach
    /// without the school. Refused **before any side effect**, with the sentence that says so,
    /// because a model told only "refused" retries blindly.
    DetachNotAuthorized,
    Store(String),
    /// A **read** of the durable task record failed (F3 Task 2 review, Astra Important).
    ///
    /// Its own variant because it is neither of the two answers a caller otherwise gets: not
    /// [`TaskError::Store`], which says a *write* was refused, and above all not
    /// [`TaskError::UnknownTask`] — a read that failed proves only that the service could not
    /// ask the record, never that the record has no such child. Folded into `UnknownTask`, a
    /// storage fault came out as a fact about the child: the caller stopped looking for work
    /// that is still on disk, and the operator never learned the record was unreadable.
    ///
    /// The **role directory** is one of these reads (§`fish_directory`): a store that cannot
    /// answer must not be answered as "no school configured", which is a fact about the user's
    /// settings the service never obtained.
    StoreRead {
        /// The store's own machine-readable code (`storage_io_error`, `storage_busy`,
        /// `storage_corrupt`, ...), so a client can tell a transient lock from a broken disk
        /// without parsing the sentence.
        code: String,
        message: String,
    },
}

impl std::fmt::Display for TaskError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            TaskError::SubtasksOff => write!(
                formatter,
                "child tasks are switched off for this workspace (harness.execution.taskChildren \
                 is 0), so nothing was spawned; do the work here"
            ),
            TaskError::DepthExhausted { depth, max } => write!(
                formatter,
                "delegation is one level deep: this task is at depth {depth} and the limit is \
                 {max}, so a child cannot spawn another child"
            ),
            TaskError::TooManyChildren { running, max } => write!(
                formatter,
                "{running} child task(s) are already running and this deployment allows {max} at \
                 once; wait for one to finish, or do the work here"
            ),
            TaskError::Budget(error) => write!(formatter, "{}", error.message()),
            TaskError::PathOutsideParentScope { path, allowed } => write!(
                formatter,
                "`{path}` is outside the scope the parent may hand down ({allowed:?}); a child can \
                 only narrow the parent's reach, never widen it"
            ),
            TaskError::UnknownTask(task) => write!(formatter, "there is no task `{task}`"),
            TaskError::NotYourChild {
                task_id,
                parent_turn_id,
            } => write!(
                formatter,
                "task `{task_id}` belongs to the parent turn `{parent_turn_id}`; a child can only \
                 be read or stopped by the turn that spawned it"
            ),
            TaskError::ParentCancelled { parent_turn_id } => write!(
                formatter,
                "the parent turn {parent_turn_id} has been cancelled: no new child is dispatched"
            ),
            TaskError::ParentFinished { parent_turn_id } => write!(
                formatter,
                "the parent turn {parent_turn_id} has already ended: no new child is dispatched"
            ),
            TaskError::BackgroundNotAuthorized { tasks } => write!(
                formatter,
                "{} child task(s) are still running; continuing them after the turn ends needs the \
                 user's explicit yes, because they would keep spending budget in the background: \
                 {tasks:?}",
                tasks.len()
            ),
            TaskError::NotResumable { task_id, reason } => write!(
                formatter,
                "`{task_id}` cannot be resumed: {reason}. Nothing was started"
            ),
            TaskError::EmptyInstruction => {
                write!(formatter, "a child task needs an instruction to work on")
            }
            TaskError::RoleNotAvailable { role_id, reason } => write!(
                formatter,
                "the role `{role_id}` cannot run a child right now: {reason}. Nothing was spawned and nothing was reserved — the work is yours to do, or the user can fix the role in 设置 › 鱼群"
            ),
            TaskError::RoleUnbuildable { role_id, reason } => write!(
                formatter,
                "the role `{role_id}` cannot run a child right now: {reason}. Nothing was spawned \
                 and nothing was reserved — fix the role (or its model) in 设置 › 鱼群 / 模型, or do \
                 the work here"
            ),
            TaskError::DetachNotAuthorized => write!(
                formatter,
                "`detach` needs the fish school switched on: the user opening it is what \
                 authorizes work that outlives this turn. Turn the school on, or spawn the child \
                 normally (this turn then waits for it)"
            ),
            TaskError::Store(message) => {
                write!(formatter, "the task record could not be written: {message}")
            }
            TaskError::StoreRead { code, message } => write!(
                formatter,
                "the store could not be read ({code}): {message}; nothing was started, and this \
                 says nothing about whether the task exists"
            ),
        }
    }
}

/// A durable record the store could not **read**, as the task surface reports it.
///
/// One mapping for every durable read on the resume path, so they all answer the same way: the
/// store's own code and sentence, and never `UnknownTask`. Reads whose subject is not a row
/// ([`directory_read_failure`]) say what they were reading.
fn store_read_failure(error: &StoreError) -> TaskError {
    TaskError::StoreRead {
        code: error.code().to_string(),
        message: error.to_string(),
    }
}

/// The **role directory** the store could not read, as the task surface reports it.
///
/// The same variant as every other durable read, with the read named in the sentence: a
/// directory that cannot be read is not a school with no roles and not a school that is off, and
/// a caller told either of those fixes the wrong thing.
fn directory_read_failure(error: &StoreError) -> TaskError {
    TaskError::StoreRead {
        code: error.code().to_string(),
        message: format!(
            "reading the fish-school directory (the committed `harness.connections` document) \
             failed: {error}"
        ),
    }
}

/// The role directory **as of one spawn**: the fish-school switch, the roles, the connections
/// they point at, and the revision all of it was read from.
///
/// One read, one revision. The spawn records those revision numbers in the durable row, so a
/// later reader can say "these were the facts at spawn" without asking today's directory.
struct FishDirectory {
    enabled: bool,
    roles: Vec<FishRole>,
    connections: serde_json::Value,
    revision: Option<u64>,
}

struct FishRole {
    role_id: String,
    name: String,
    kind: String,
    enabled: bool,
    connection_id: String,
    model_id: String,
}

impl FishDirectory {
    /// The role the parent may spawn, or the sentence that says why it may not.
    fn ready_role(&mut self, role_id: &str) -> Result<FishRole, TaskError> {
        let refused = |reason: &str| TaskError::RoleNotAvailable {
            role_id: role_id.to_string(),
            reason: reason.to_string(),
        };
        if !self.enabled {
            return Err(refused(
                "the fish school is off (设置 › 鱼群 的开关没开). A role can only spawn while the school is enabled",
            ));
        }
        let Some(role) = self.roles.iter().find(|role| role.role_id == role_id) else {
            let known: Vec<&str> = self
                .roles
                .iter()
                .map(|role| role.role_id.as_str())
                .collect();
            return Err(refused(&format!(
                "no such role is configured (configured: {known:?})"
            )));
        };
        if !role.enabled {
            return Err(refused(
                "the role is disabled in 设置 › 鱼群; enable it there before delegating to it",
            ));
        }
        if role.model_id.is_empty() || role.connection_id.is_empty() {
            return Err(refused(
                "the role has no model yet; pick one in 设置 › 鱼群 before delegating to it",
            ));
        }
        if !connections_have_model(&self.connections, &role.connection_id, &role.model_id) {
            return Err(refused(
                "the model this role points at is not in the connections directory any more; \
                 pick a listed model for it in 设置 › 鱼群",
            ));
        }
        Ok(FishRole {
            role_id: role.role_id.clone(),
            name: role.name.clone(),
            kind: role.kind.clone(),
            enabled: role.enabled,
            connection_id: role.connection_id.clone(),
            model_id: role.model_id.clone(),
        })
    }

    /// Which connection/protocol the running model belongs to, from **this** document.
    ///
    /// A model listed on exactly one connection is a fact; one listed on several is ambiguous
    /// and one listed nowhere is unknown — both answer `None`, because a guess written into
    /// durable history is worse than an honest blank.
    fn locate_model(&self, model_id: &str) -> Option<(String, String)> {
        if model_id.is_empty() {
            return None;
        }
        let mut found: Option<(String, String)> = None;
        for connection in self
            .connections
            .get("connections")
            .and_then(serde_json::Value::as_array)
            .into_iter()
            .flatten()
        {
            let connection_id = connection
                .get("connectionId")
                .and_then(serde_json::Value::as_str)
                .unwrap_or("");
            let lists_model = connection
                .get("models")
                .and_then(serde_json::Value::as_array)
                .map(|models| {
                    models.iter().any(|model| {
                        model.get("id").and_then(serde_json::Value::as_str) == Some(model_id)
                    })
                })
                .unwrap_or(false);
            if !lists_model || connection_id.is_empty() {
                continue;
            }
            if found.is_some() {
                return None;
            }
            let protocol = connection
                .get("protocol")
                .and_then(serde_json::Value::as_str)
                .unwrap_or("")
                .to_string();
            found = Some((connection_id.to_string(), protocol));
        }
        found
    }
}

fn connections_have_model(
    connections: &serde_json::Value,
    connection_id: &str,
    model_id: &str,
) -> bool {
    connections
        .get("connections")
        .and_then(serde_json::Value::as_array)
        .into_iter()
        .flatten()
        .any(|connection| {
            connection
                .get("connectionId")
                .and_then(serde_json::Value::as_str)
                == Some(connection_id)
                && connection
                    .get("models")
                    .and_then(serde_json::Value::as_array)
                    .map(|models| {
                        models.iter().any(|model| {
                            model.get("id").and_then(serde_json::Value::as_str) == Some(model_id)
                        })
                    })
                    .unwrap_or(false)
        })
}

/// A process a child started, as something the service can end and then *verify* ended.
///
/// Termination alone is not enough: `stopped()` is the evidence, and quiescence is only
/// reported when every registered process says so.
pub trait RegisteredProcess: Send + Sync {
    fn terminate(&self) -> bool;
    fn stopped(&self) -> bool;
    fn describe(&self) -> String;
}

/// Every process a child registered, with the task it belongs to.
type RegisteredProcesses = Vec<(TaskId, Arc<dyn RegisteredProcess>)>;

#[derive(Clone, Default)]
pub struct ProcessRegistry {
    inner: Arc<Mutex<RegisteredProcesses>>,
}

impl ProcessRegistry {
    pub fn new() -> ProcessRegistry {
        ProcessRegistry::default()
    }

    pub fn register(&self, task_id: impl Into<TaskId>, process: Arc<dyn RegisteredProcess>) {
        self.inner
            .lock()
            .expect("process registry")
            .push((task_id.into(), process));
    }

    pub fn len(&self) -> usize {
        self.inner.lock().expect("process registry").len()
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    /// Ends every process belonging to `task_id` (all of them when `None`) and returns the
    /// descriptions of the ones that did **not** prove they stopped.
    pub fn terminate(&self, task_id: Option<&str>) -> Vec<String> {
        let entries: Vec<(TaskId, Arc<dyn RegisteredProcess>)> = self
            .inner
            .lock()
            .expect("process registry")
            .iter()
            .filter(|(id, _)| task_id.map(|want| want == id).unwrap_or(true))
            .cloned()
            .collect();
        let mut survivors = Vec::new();
        for (id, process) in entries {
            let _ = process.terminate();
            if !process.stopped() {
                survivors.push(format!("{}: {}", id, process.describe()));
            }
        }
        survivors
    }

    /// Every registered process that cannot prove it stopped.
    pub fn still_running(&self) -> Vec<String> {
        self.inner
            .lock()
            .expect("process registry")
            .iter()
            .filter(|(_, process)| !process.stopped())
            .map(|(id, process)| format!("{}: {}", id, process.describe()))
            .collect()
    }

    /// The same question for **one** child: what of *this* task cannot prove it stopped.
    ///
    /// A per-child stop must not report the whole registry: another child's stubborn process is
    /// not evidence that the one the user stopped is still running.
    pub fn still_running_for(&self, task_id: &str) -> Vec<String> {
        self.inner
            .lock()
            .expect("process registry")
            .iter()
            .filter(|(id, process)| id == task_id && !process.stopped())
            .map(|(id, process)| format!("{}: {}", id, process.describe()))
            .collect()
    }
}

/// Everything a child runner needs. Built by the service, never by the model.
#[derive(Clone)]
pub struct ChildRunContext {
    pub task_id: TaskId,
    pub parent_turn_id: String,
    pub child_session_id: String,
    pub child_branch_id: String,
    pub instruction: String,
    pub workspace_mode: WorkspaceMode,
    /// Where the child works: the shared tree for `read_only`, its own snapshot for
    /// `isolated_write`.
    pub workspace_root: PathBuf,
    pub allowed_paths: Vec<String>,
    pub granted_requests: u64,
    /// The wall clock and tool time this child was given, resolved once at spawn. A runner
    /// reads it to bound its own turn; the service enforces the same numbers from outside,
    /// because a runner is not required to honour them (§8.3 "deadline" is a gate on the
    /// wrapper, not a promise from the child).
    pub limits: ChildLimits,
    /// The batch brief this child shares with its siblings (F3 Task 1). `None` = a single
    /// spawn or an old row: the child then gets exactly the section it always got.
    pub brief: Option<ChildBrief>,
    pub base_digest: String,
    pub base: Arc<BTreeMap<String, String>>,
    /// The one ledger, shared with the parent. Every model request the child makes is charged
    /// here; a child cannot hold a second copy that would let it outspend the pool.
    pub pool: Arc<Mutex<BudgetPool>>,
    pub processes: Arc<ProcessRegistry>,
    /// Which run of this child this is: `0` for the spawn, `1..` for each resume (F3 Task 4).
    ///
    /// A resume reuses the child's session on purpose, but it is a **new turn**: the durable
    /// dedup table keys a submission on `(identity, submission_id)`, and the identity already
    /// carries the child session — so two runs that built the same submission id would be the
    /// same submission with a different payload, which the store refuses as a conflict. The
    /// first run therefore keeps the ids it always had, and every later run namespaces them
    /// with its own index.
    pub run_index: u32,
}

/// What a child runner reports back. The summary is what the parent's context pays for.
#[derive(Clone, Debug)]
pub struct ChildRunOutcome {
    pub kind: ResultKind,
    pub summary: String,
    pub changed_paths: Vec<ChangedPath>,
    pub artifact_refs: Vec<ArtifactRef>,
    pub verification_state: VerificationState,
}

impl ChildRunOutcome {
    pub fn failed(summary: impl Into<String>) -> ChildRunOutcome {
        ChildRunOutcome {
            kind: ResultKind::Failed,
            summary: summary.into(),
            changed_paths: Vec::new(),
            artifact_refs: Vec::new(),
            verification_state: VerificationState::Unverified,
        }
    }

    pub fn cancelled(summary: impl Into<String>) -> ChildRunOutcome {
        ChildRunOutcome {
            kind: ResultKind::Cancelled,
            summary: summary.into(),
            changed_paths: Vec::new(),
            artifact_refs: Vec::new(),
            verification_state: VerificationState::Unverified,
        }
    }
}

/// Runs one child. The runner owns the transport (a real turn, in [`crate::tasks::runner`]); the
/// service owns the lifecycle, the budget and the records.
/// One spawn's **pinned** runner state: the identity written into the durable row and the
/// provider that will actually serve the child.
///
/// Why this type exists: reading the identity at spawn and reading the runner's parts again
/// inside `run` is a race. A `set_parts` in between (a model or settings change) and the row
/// names a provider the child never used — history that is wrong in the one field it exists to
/// protect. A plan is captured **once**, before any side effect, and both the snapshot and the
/// run come from that same object.
///
/// It is also the seam F2 Task 2 needs: resolving the role's provider happens inside `pin()`,
/// from the spawn-time snapshot, so an already-started child never re-resolves.
pub trait ChildPlan: Send + Sync {
    /// What this plan will run as. `None` = the plan cannot state it; the row then records
    /// `null` rather than a guess.
    fn identity(&self) -> Option<crate::tasks::model::ChildIdentity>;

    /// Run the child. Consuming (`Box<Self>`) because the plan owns what the future needs: no
    /// borrow of the runner remains, so nothing can be swapped underneath it.
    fn into_run(
        self: Box<Self>,
        ctx: ChildRunContext,
        cancel: CancelToken,
    ) -> BoxFut<'static, ChildRunOutcome>;
}

/// What the parent asked for at spawn, in the shape the runner needs to pin a child.
///
/// It carries the **snapshot**, not a way to look one up: the connections document is read once
/// by the service (for the role check) and handed over as a value, so a role child is built from
/// the directory as it was at that spawn. A later save cannot change a pinned child, because the
/// plan holds what it built from this value.
#[derive(Clone, Debug)]
pub struct ChildSpawnFacts {
    /// A resume continues the child that already ran: the execution target is rebuilt from the
    /// **frozen** snapshot, never from today's directory and never from the parent's model.
    pub snapshot: Option<ExecSnapshot>,
    /// The role the parent named, when it named one.
    pub role_id: Option<String>,
    /// That role's configured `(connectionId, modelId)`. `None` = no role, or a role whose model
    /// the service already refused (so a plan never has to invent one).
    pub role_model: Option<(String, String)>,
    /// The `harness.connections` document as of this spawn (`Null` when there is none).
    pub connections: serde_json::Value,
}

impl ChildSpawnFacts {
    /// A spawn that named no role: the child is built exactly as it was before the school.
    pub fn without_role() -> ChildSpawnFacts {
        ChildSpawnFacts {
            snapshot: None,
            role_id: None,
            role_model: None,
            connections: serde_json::Value::Null,
        }
    }
}

pub trait ChildRunner: Send + Sync {
    fn run(&self, ctx: ChildRunContext, cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome>;

    /// Pin everything this child will run with, **once per spawn**.
    ///
    /// The service prefers this over [`ChildRunner::run`]: it takes the identity and the run
    /// from the same object, so a `set_parts` between the two cannot make them disagree.
    /// `None` = "this runner has nothing to pin" (simple doubles); the service then falls back
    /// to `run` and records no identity, which is honest for a runner that cannot state one.
    ///
    /// `Err` means **the child cannot be built at all** (a role whose connection has no key, a
    /// model whose facts declare no window). It is returned before any side effect, so a refusal
    /// here leaves no task id, no reservation and no row.
    fn pin(&self, _facts: &ChildSpawnFacts) -> Result<Option<Box<dyn ChildPlan>>, TaskError> {
        Ok(None)
    }

    /// The workspace this runner's children work in (`None` = it cannot state one).
    ///
    /// It exists for F3B C3: a merge proposal rebuilt after this turn's state was reclaimed
    /// needs the parent's tree, and the runner already holds it — the alternative would be a
    /// second copy of "which directory is this conversation's workspace" in the store.
    fn workspace_root(&self) -> Option<PathBuf> {
        None
    }
}

/// What a resume answered. `status` is `running` (admitted now) or `queued` (accepted, waiting
/// for a slot); `child_session_id` is the **same** session the child already had.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct ResumeReceipt {
    pub task_id: TaskId,
    pub status: String,
    pub child_session_id: String,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct SpawnReceipt {
    pub task_id: TaskId,
    pub status: String,
    pub child_session_id: String,
    /// What the pool actually promised — may be less than asked.
    pub granted_requests: u64,
    /// The wall clock this child actually got, after clamping. `0` means nobody stated a total.
    /// Stated on the receipt so the caller (and the model reading the answer) can see the number
    /// that will be enforced rather than the number it asked for.
    pub wall_clock_ms: u64,
    /// True when `wall_clock_ms` is `0` because no total wall clock applies. A reader that sees
    /// `0` cannot otherwise tell "unlimited" from "not stated by this response".
    #[serde(default)]
    pub wall_clock_unlimited: bool,
    /// The cumulative tool time this child actually got, in milliseconds. `0` means no total.
    pub tool_time_ms: u64,
    /// True when tool time has no cumulative total; individual calls are bounded by no progress.
    #[serde(default)]
    pub tool_time_unlimited: bool,
}

/// What the parent must do with children that are still running when it ends.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ParentFinish {
    /// Cancel every remaining child (the default).
    CancelRemaining,
    /// Keep them running as a background goal — only with the user's explicit authorization.
    BackgroundGoal { authorized_by_user: bool },
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct ParentFinishReport {
    pub cancelled: Vec<TaskId>,
    pub continued: Vec<TaskId>,
    pub released_requests: u64,
    pub quiescent: bool,
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct QuiescenceReport {
    pub parent_turn_id: String,
    /// New spawns were refused from this point on.
    pub dispatch_closed: bool,
    pub cancel_requested: usize,
    /// Children whose state is terminal.
    pub settled: usize,
    /// Children whose result has been recorded and read back.
    pub results_drained: usize,
    pub processes_registered: usize,
    /// Registered processes that could not prove they stopped. Non-empty ⇒ not quiescent.
    pub processes_still_running: Vec<String>,
    /// Reservations given back by this cancel: only those of children whose record is **written**.
    /// A child whose settlement the store refused keeps its reservation (and its liveness claim)
    /// until that record lands — see [`TaskService::retry_pending_settlements`].
    pub released_requests: u64,
    /// True only when every child is terminal, every process proved it stopped, and the drain
    /// finished inside its bound.
    pub quiescent: bool,
}

#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct RestartReport {
    /// Children a previous process left unfinished **and** that had no recorded result.
    /// Each is now `unknown`.
    pub unknown: Vec<TaskId>,
    /// Children a previous process left `queued`. Nobody will ever grant them a slot, so each is
    /// closed as `settled` with a `cancelled` result that says it never started.
    pub not_started: Vec<TaskId>,
    /// Children a previous process left in a live state although they had already recorded a
    /// result (a kill landing between the result write and the state write). The result is the
    /// stronger fact, so it is kept as recorded and only the state is corrected to match it.
    pub recovered: Vec<TaskId>,
    /// Rows the pass skipped: this process is running that child right now (the store's live
    /// registry says so), or the row moved on while the pass was reading it.
    ///
    /// A row that says `running` is evidence about a previous process only when nothing in this
    /// process holds that child. Two services on one store (a rebuild, a second harness in a test)
    /// must never settle each other's work, so anything live is left exactly as it is — and named
    /// here, so "it was skipped" is not confused with "there was nothing to do".
    pub kept_live: Vec<TaskId>,
    /// Always empty, and that is the rule: an unsettled side effect is never re-run.
    pub rerun: Vec<TaskId>,
    /// Set only by the infallible [`TaskService::reconcile_after_restart`] wrapper when the store
    /// refused a read or a write. The production entry point does not take this path: it calls
    /// [`TaskService::reconcile_after_restart_checked`] and fails the open instead.
    pub failure: Option<String>,
}

/// A child the parent asked for that is **waiting for a concurrency slot** (F3 Task 2).
///
/// Everything that must not change while it waits is captured at **enqueue** time: the request,
/// the brief, the identity/limits read from the committed directory, and the pinned plan. A child
/// that waited therefore runs the model/connection snapshot it was accepted with — the user's
/// configuration may change in the meantime, and that only affects later spawns.
struct QueuedChild {
    scope: ParentScope,
    request: SpawnRequest,
    brief: Option<ChildBrief>,
    limits: ChildLimits,
    allowed_paths: Vec<String>,
    child_branch_id: String,
    plan: Option<Box<dyn ChildPlan>>,
}

/// A settlement between "decided" and "written down".
///
/// Built before the durable write and cleared only after that write lands, so a refused attempt
/// keeps the exact record it was trying to make: the kind, the summary, the revision, the history
/// lines and the reservation they belong to. Recomputing it on the retry would read a cancel token
/// that has since been tripped, and would rewrite a run that committed as a stop that never
/// happened.
type ChildDeadlineUsage = (pet_kernel::Identity, pet_kernel::event::TurnUsage);

struct PendingSettlement {
    deadline_usage: Option<ChildDeadlineUsage>,
    /// The run this record is about; the store's guard is this number.
    generation: u64,
    /// The terminal state the row moves to (`settled` / `unknown`).
    wanted: &'static str,
    /// The phase published with it — the same statement, in memory.
    phase: ChildPhase,
    result: TaskResult,
    row: TaskResultRow,
    /// The history lines this settlement publishes, in order.
    events: Vec<TaskEvent>,
    /// Why the last durable attempt was refused. `None` until one is.
    failure: Option<String>,
}

pub(super) struct ChildSlot {
    pub(super) state: ChildState,
    /// The execution-time snapshot recorded at spawn (§13.1). It lives on the slot rather than
    /// on `ChildState` so the fold's own event payloads do not grow a field none of them read;
    /// `tree()` and `task.read` are the two readers.
    identity: TaskIdentity,
    cancel: CancelToken,
    /// The resolved wall clock and one tool-time clock for this child. The clock is shared
    /// with the runner's tool wrapper and read here at settlement, which is how the result
    /// can name *which* dimension ran out.
    limits: ChildLimits,
    /// Fires when the child's result has been recorded. The receiver is stored **before** the task
    /// is spawned: a `JoinHandle` stored afterwards has a window in which a cancel sees `None` and
    /// the child is never awaited, which is exactly how a drain reports `settled: 1` for two
    /// children (W16-D6 red 2).
    done: Option<tokio::sync::oneshot::Receiver<()>>,
    pub(super) consumed: bool,
    /// The last step this child reported, so a repeated report is a heartbeat rather than a
    /// second history line.
    progress_note: Option<String>,
    /// What this child had spent when that step was written. A progress line carries the
    /// **delta** since the last one (the fold adds them up), so the delta has to be taken
    /// against a number the service holds, not against the line before it.
    progress_total: u64,
    /// When that step was reported. A projection that shows "current step" without saying how
    /// old it is cannot tell a stuck child from a busy one.
    progress_at_ms: u64,
    /// `Some` while this child is queued: what `admit_next` needs to start it. Taken (set to
    /// `None`) the moment it is admitted, so a slot can never be started twice.
    queued: Option<Box<QueuedChild>>,
    /// The child's own branch, its instruction and the paths it was scoped to. Kept on the slot
    /// because a **resume** continues this child: same session, same branch, same reach — the
    /// row carries the identity, and these three are what the next run needs to be that child.
    child_branch_id: String,
    allowed_paths: Vec<String>,
    /// How many times this child has been started (F3 Task 4). `0` until it runs; a resume
    /// bumps it, and the run namespaces its turn/submission ids with it.
    runs: u32,
    /// Was this child explicitly detached at spawn (F3B Task C1)? Mirrors the durable column, so
    /// the parent's finish is decided from what the spawn recorded, not from today's config.
    detached: bool,
    /// Which run of this child the slot currently describes (F3 durable lifecycle).
    ///
    /// `1` at spawn, +1 at every admitted resume — the same number the durable row carries, and
    /// the one the settlement writes its result at. The two move together: the admission statement
    /// moves the row's generation and this field is set from what it returned, so a settlement can
    /// never close a run the slot is not about.
    run_generation: u64,
    /// The settlement this child is owed and has not had written down yet. `Some` is the service
    /// saying "this child is deliberately left non-terminal": its record was refused, so a
    /// terminal phase published over it would state a fact the store does not have. The retry
    /// writes **this**, never a re-decision.
    pending_settle: Option<Box<PendingSettlement>>,
    /// `true` while one thread is inside the durable write. A second settlement of the same child
    /// (a stop racing a child that outlived its own drain) leaves it alone instead of writing it
    /// twice, refunding twice or adding two history lines.
    settle_in_flight: bool,
}

/// What a parent turn left behind when its state was reclaimed.
///
/// `kept` answers "is this turn still spending?": the turn ended, but a child it started is
/// still running and still charging the pool, so the pool is kept until that child settles.
/// `ledger` carries the pool's final numbers when the state was actually dropped — the same
/// numbers are written to the audit trail, so they outlive the state.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct EndTurnReport {
    pub kept: bool,
    pub live_children: usize,
    pub ledger: Option<SpendLedger>,
    pub released: u64,
    pub audit_error: Option<String>,
}

pub(super) struct ParentState {
    pool: Arc<Mutex<BudgetPool>>,
    /// The total wall clock the **turn** is bounded by, when its runner has one (explicit ask
    /// or a stated non-default number). `None` = nobody stated one.
    ///
    /// Children inherit this at spawn: a child cannot be told "no total" while the turn that
    /// owns it is running against a number somebody stated. Read at spawn, so a later top-up
    /// does not retroactively widen a child that already resolved its bounds.
    explicit_wall_clock_ms: Option<u64>,
    dispatch_open: bool,
    /// The parent turn reached its terminal. The state is kept after this only for the
    /// children still running; see [`TaskService::end_turn`] and [`TaskService::settle`].
    parent_finished: bool,
    merge: Option<FrozenMerge>,
    pub(super) children: BTreeMap<TaskId, ChildSlot>,
    /// Queued children in the order the parent asked for them: admission walks this front to
    /// back, which is what makes "the next one starts" follow the batch's own order rather than
    /// whichever child happened to finish first.
    queue: VecDeque<TaskId>,
    events: Vec<TaskEvent>,
    pub(super) workspace_root: PathBuf,
}

impl ParentState {
    fn new(parent_turn_id: &str, workspace_root: PathBuf, bound: RequestBound) -> ParentState {
        ParentState {
            pool: Arc::new(Mutex::new(BudgetPool::with_bound(parent_turn_id, bound))),
            explicit_wall_clock_ms: None,
            dispatch_open: true,
            parent_finished: false,
            merge: None,
            children: BTreeMap::new(),
            queue: VecDeque::new(),
            events: Vec::new(),
            workspace_root,
        }
    }
}

/// The service. One per process; parents are addressed by turn id.
pub struct TaskService {
    config: TaskConfig,
    runner: Arc<dyn ChildRunner>,
    store: Option<Store>,
    root: PathBuf,
    counter: AtomicU64,
    parents: Mutex<BTreeMap<String, ParentState>>,
    processes: Arc<ProcessRegistry>,
}

impl TaskService {
    pub fn new(
        config: TaskConfig,
        runner: Arc<dyn ChildRunner>,
        root: impl Into<PathBuf>,
    ) -> Arc<TaskService> {
        Arc::new(TaskService {
            config,
            runner,
            store: None,
            root: root.into(),
            counter: AtomicU64::new(0),
            parents: Mutex::new(BTreeMap::new()),
            processes: Arc::new(ProcessRegistry::new()),
        })
    }

    /// The same service with the durable record attached. Called before the service is shared.
    pub fn with_store(mut self: Arc<Self>, store: Store) -> Arc<TaskService> {
        Arc::get_mut(&mut self)
            .expect("the service is attached to the store before it is shared")
            .store = Some(store);
        self
    }

    pub fn config(&self) -> TaskConfig {
        self.config
    }

    /// The fish-school directory as of *now*, plus the revision it was read at (F2).
    ///
    /// Read from the store on every spawn rather than cached: a role the user enabled a moment
    /// ago must be spawnable in the next turn, and a role they disabled must stop being
    /// spawnable at once. The document is the only source — this never looks at a Python
    /// projection, a launch argument or a provider instance.
    ///
    /// A store that **cannot answer** is an [`Err`], never an empty document. `None` is the
    /// document of a profile that never configured a school, and only a read that succeeded can
    /// say that: folding a storage fault into it made the school read as switched off and every
    /// role as unconfigured — a fact about the user's settings the service never obtained.
    fn fish_directory(&self) -> Result<FishDirectory, TaskError> {
        let row = match &self.store {
            Some(store) => store
                .config_get(crate::config_service::CONNECTIONS_NAMESPACE)
                .map_err(|error| directory_read_failure(&error))?,
            None => None,
        };
        let (document, revision) = match row {
            Some(row) => (row.document, Some(row.revision)),
            None => (serde_json::Value::Null, None),
        };
        let school = document.get("fishSchool");
        let enabled = school
            .and_then(|school| school.get("enabled"))
            .and_then(serde_json::Value::as_bool)
            .unwrap_or(false);
        let mut roles = Vec::new();
        for role in school
            .and_then(|school| school.get("roles"))
            .and_then(serde_json::Value::as_array)
            .into_iter()
            .flatten()
        {
            let text = |key: &str| {
                role.get(key)
                    .and_then(serde_json::Value::as_str)
                    .unwrap_or("")
                    .trim()
                    .to_string()
            };
            let connection_id = role
                .get("modelRef")
                .and_then(|reference| reference.get("connectionId"))
                .and_then(serde_json::Value::as_str)
                .unwrap_or("")
                .trim()
                .to_string();
            let model_id = role
                .get("modelRef")
                .and_then(|reference| reference.get("modelId"))
                .and_then(serde_json::Value::as_str)
                .unwrap_or("")
                .trim()
                .to_string();
            roles.push(FishRole {
                role_id: text("roleId"),
                name: text("name"),
                kind: text("kind"),
                enabled: role
                    .get("enabled")
                    .and_then(serde_json::Value::as_bool)
                    .unwrap_or(true),
                connection_id,
                model_id,
            });
        }
        Ok(FishDirectory {
            enabled,
            roles,
            connections: document,
            revision,
        })
    }

    /// The store this service writes its task facts to, when it has one.
    ///
    /// `stored::durable_children_for` needs it to answer for a turn this process no longer
    /// holds; a service without a store has no durable facts to offer and answers `None`.
    pub(crate) fn store_ref(&self) -> Option<&Store> {
        self.store.as_ref()
    }

    /// The execution-time snapshot of one child this process holds (for `task.read`).
    pub fn identity_of(&self, task_id: &str) -> Option<TaskIdentity> {
        self.parents
            .lock()
            .expect("task state")
            .values()
            .find_map(|state| {
                state
                    .children
                    .get(task_id)
                    .map(|slot| slot.identity.clone())
            })
    }

    /// The tool table offers `task.*` only when subtasks are on.
    pub fn enabled(&self) -> bool {
        !self.config.is_off()
    }

    /// How many children may run at once **now**.
    ///
    /// The stored `harness.execution.taskChildren` when a save stated one, else what this
    /// process was launched with. Read at each spawn (and for the projection) rather than
    /// cached: a save applies to the next spawn, and a running child is never stopped by it.
    /// The tool table is still built from the launch value — a save that sets 0 keeps the tools
    /// registered and refuses at spawn, which is the same refusal a launch-time 0 produces.
    pub fn child_cap(&self) -> usize {
        match &self.store {
            Some(store) => {
                crate::config_service::configured_task_children(store, self.config.max_children())
            }
            None => self.config.max_children(),
        }
    }

    fn next_task_id(&self) -> TaskId {
        let n = self.counter.fetch_add(1, Ordering::SeqCst) + 1;
        format!("task:{}-{:04}", pet_kernel::time::now_epoch_millis(), n)
    }

    /// Reuse an existing meter only when the caller agrees on its policy.
    pub fn begin_turn(
        &self,
        parent_turn_id: &str,
        workspace_root: impl Into<PathBuf>,
        work_requests: Option<u64>,
    ) -> Result<Arc<Mutex<BudgetPool>>, String> {
        self.begin_turn_with_wall_clock(parent_turn_id, workspace_root, work_requests, None)
    }

    /// The same turn start, carrying the total wall clock the **turn's own loop** is bounded
    /// by (when anybody stated one). Children spawned later inherit it, so their receipt, the
    /// task view and their own instructions state the number that will really stop them.
    pub fn begin_turn_with_wall_clock(
        &self,
        parent_turn_id: &str,
        workspace_root: impl Into<PathBuf>,
        work_requests: Option<u64>,
        wall_clock_ms: Option<u64>,
    ) -> Result<Arc<Mutex<BudgetPool>>, String> {
        let bound = RequestBound::from_work(work_requests)?;
        let mut parents = self.parents.lock().expect("task state");
        let state =
            self.parent_state(&mut parents, parent_turn_id, workspace_root.into(), bound)?;
        state.explicit_wall_clock_ms = wall_clock_ms.filter(|value| *value > 0);
        Ok(Arc::clone(&state.pool))
    }

    fn parent_state<'a>(
        &self,
        parents: &'a mut BTreeMap<String, ParentState>,
        owner: &str,
        workspace: PathBuf,
        bound: RequestBound,
    ) -> Result<&'a mut ParentState, String> {
        use std::collections::btree_map::Entry;
        match parents.entry(owner.to_owned()) {
            Entry::Occupied(entry) => {
                if entry.get().pool.lock().expect("budget pool").bound() != bound {
                    return Err(format!("conflicting request policy for {owner}"));
                }
                Ok(entry.into_mut())
            }
            Entry::Vacant(entry) => {
                if let Some(store) = &self.store {
                    if store
                        .task_budget_audit(owner)
                        .map_err(|error| error.to_string())?
                        .is_some()
                    {
                        return Err(format!("the request ledger for {owner} is already settled"));
                    }
                }
                Ok(entry.insert(ParentState::new(owner, workspace, bound)))
            }
        }
    }

    /// The parent turns that still hold state: the ones running now, plus the ones whose
    /// children are still running. A turn that ended with nothing left behind holds nothing,
    /// so this number stays bounded by what is actually alive rather than by how long the
    /// process has been serving turns.
    pub fn held_turns(&self) -> Vec<String> {
        self.parents
            .lock()
            .expect("task state")
            .keys()
            .cloned()
            .collect()
    }

    pub(crate) fn has_parent(&self, turn_id: &str) -> bool {
        self.parents
            .lock()
            .expect("task state")
            .contains_key(turn_id)
    }

    pub fn held_turn_count(&self) -> usize {
        self.parents.lock().expect("task state").len()
    }

    /// A child reported a step of its own turn (a model reply, a tool it started).
    ///
    /// Returns whether this was a *new* step. A child that re-reports the step it is already
    /// on is a heartbeat, not progress: the display stream repeats, and a progress line per
    /// repeat would turn one piece of work into a hundred rows.
    pub fn record_progress(&self, child_session_id: &str, note: &str) -> bool {
        let mut parents = self.parents.lock().expect("task state");
        let mut found = None;
        for (parent_turn_id, state) in parents.iter_mut() {
            if let Some((task_id, slot)) = state
                .children
                .iter_mut()
                .find(|(_, slot)| slot.state.child_session_id == child_session_id)
            {
                found = Some((
                    parent_turn_id.clone(),
                    task_id.clone(),
                    state.pool.clone(),
                    slot,
                ));
                break;
            }
        }
        let Some((parent_turn_id, task_id, pool, slot)) = found else {
            // A step from a child this process does not hold (already reclaimed, or never
            // ours): there is no history to add it to.
            return false;
        };
        if slot.progress_note.as_deref() == Some(note) {
            // The same step again. The display stream repeats; the history does not.
            return false;
        }
        let spent = pool.lock().expect("budget pool").spent_by(&task_id);
        let units = spent.saturating_sub(slot.progress_total);
        slot.progress_total = spent;
        // A child that is making progress is not stuck in a tool: the same durable step that
        // proves "still working" also restarts the no-progress tool bound. This is the existing
        // progress source, not a second timer kept beside it.
        slot.limits.tool.note_progress();
        slot.progress_note = Some(note.to_string());
        slot.progress_at_ms = pet_kernel::time::now_epoch_millis() as u64;
        // A child that reports a step is running: the phase the fold derives from the same
        // line (`Spawned` -> `Running`) is also the phase the live projection should show.
        if slot.state.phase == ChildPhase::Spawned {
            slot.state.phase = ChildPhase::Running;
        }
        let child_session_id = slot.state.child_session_id.clone();
        // Re-borrow the parent state for its own history: `slot` borrows it.
        let events = &mut parents
            .get_mut(&parent_turn_id)
            .expect("the parent state the child was found under")
            .events;
        events.push(TaskEvent::new(
            TaskEventKind::Progress,
            task_id,
            parent_turn_id,
            child_session_id,
            0,
            units,
            Some(note.to_string()),
        ));
        true
    }

    /// Ends a parent turn, and reclaims its state unless a child still needs it.
    ///
    /// Called after the turn's terminal is durable. What is kept is decided by one question:
    /// can anything still spend this pool? A child that is still running can — it charges on
    /// every request — so the state stays until the last child settles (`settle` calls the
    /// same reclamation after the child's own record is written). A turn that ended with
    /// nothing running has nothing left to bound, and keeping its state would mean one pool
    /// per turn for as long as the process lives.
    ///
    /// The pool is never dropped earlier than this: both turn entry points call it after
    /// `run_turn` returned.
    pub fn end_turn(&self, parent_turn_id: &str) -> EndTurnReport {
        // A turn that ended **normally** must not cancel a detached child that was still waiting
        // for a slot: the queue is exactly where the work the user's school authorized sits until
        // capacity frees, and `admit_next` keeps starting it after the turn is gone. A turn that
        // was **stopped** keeps nothing — its dispatch is already closed (and its queue already
        // drained) by `cancel_parent`, which is the one action that ends queued work.
        let keep = if self.dispatch_is_open(parent_turn_id) {
            self.queued_detached(parent_turn_id)
        } else {
            Vec::new()
        };
        self.drain_queue(
            parent_turn_id,
            "the parent turn ended before this child got a slot",
            &keep,
        );
        // A settlement that was decided but refused gets one more try here, before the turn
        // counts what is still live: an unwritten record is not a live child, but the slot cannot
        // be reclaimed while it is the only copy of what that child did.
        self.retry_pending_settlements(parent_turn_id);
        {
            let mut parents = self.parents.lock().expect("task state");
            let Some(state) = parents.get_mut(parent_turn_id) else {
                // Nothing was ever created for this turn (no request was charged), so there is
                // nothing to reclaim and nothing to report.
                return EndTurnReport::default();
            };
            state.parent_finished = true;
            let live_children = state
                .children
                .values()
                .filter(|slot| !slot.state.phase.is_terminal())
                .count();
            if live_children > 0 {
                let ledger = state.pool.lock().expect("budget pool").ledger();
                return EndTurnReport {
                    kept: true,
                    live_children,
                    ledger: Some(ledger),
                    released: 0,
                    audit_error: None,
                };
            }
        }
        self.drop_finished_turn(parent_turn_id).unwrap_or_default()
    }

    /// Drops a finished turn's state once no child of it can still charge the pool. Returns
    /// what was dropped, or `None` when the state was kept (a child is still running) or was
    /// never created.
    fn drop_finished_turn(&self, parent_turn_id: &str) -> Option<EndTurnReport> {
        let (ledger, released, audit_error) = {
            let mut parents = self.parents.lock().expect("task state");
            let state = parents.get(parent_turn_id)?;
            if !state.parent_finished
                || state
                    .children
                    .values()
                    .any(|slot| !slot.state.phase.is_terminal())
            {
                return None;
            }
            // Reservations nobody can spend any more go back before the pool goes away: the
            // numbers in the audit row are then the turn's final ones, not a snapshot with a
            // promise still in it.
            let released = state.pool.lock().expect("budget pool").release_all();
            let ledger = state.pool.lock().expect("budget pool").ledger();
            let audit_error = self
                .record_task_budget(parent_turn_id, &ledger, released)
                .err();
            if let Some(error) = &audit_error {
                eprintln!("task_budget write for {parent_turn_id}: {error}");
            }
            parents.remove(parent_turn_id);
            (ledger, released, audit_error)
        };
        Some(EndTurnReport {
            kept: false,
            live_children: 0,
            ledger: Some(ledger),
            released,
            audit_error,
        })
    }

    /// The turn's budget, written where it outlives the state that held it.
    ///
    /// Without this row, reclaiming a finished turn would delete the only copy of what the
    /// turn spent: the pool is the ledger, and the pool is exactly what is reclaimed. The row
    /// is the same accounting the live `ledger()` reported, stated once, at the end.
    fn record_task_budget(
        &self,
        parent_turn_id: &str,
        ledger: &SpendLedger,
        released: u64,
    ) -> Result<(), String> {
        let Some(store) = &self.store else {
            return Ok(());
        };
        store
            .audit("task_budget", ledger.audit_detail(parent_turn_id, released))
            .map_err(|error| error.to_string())
    }

    fn projected_ledger(&self, parent_turn_id: &str) -> Option<SpendLedger> {
        if let Some(ledger) = self.ledger(parent_turn_id) {
            return Some(ledger);
        }
        match self.store.as_ref()?.task_budget_audit(parent_turn_id) {
            Ok(row) => row.as_ref().and_then(SpendLedger::from_audit),
            Err(error) => {
                eprintln!("task_budget read for {parent_turn_id}: {error}");
                None
            }
        }
    }

    fn parent_pool(&self, parent_turn_id: &str) -> Option<Arc<Mutex<BudgetPool>>> {
        self.parents
            .lock()
            .expect("task state")
            .get(parent_turn_id)
            .map(|state| Arc::clone(&state.pool))
    }

    /// Spawns one child. The reservation happens before any work starts, so a fan-out that
    /// cannot afford its children refuses them instead of discovering it half way.
    pub async fn spawn(
        self: &Arc<Self>,
        parent: &ParentScope,
        request: SpawnRequest,
    ) -> Result<SpawnReceipt, TaskError> {
        self.spawn_with_brief(parent, request, None).await
    }

    /// Start a **batch** (F3 Task 1): one shared brief, 2–4 role jobs, input order preserved.
    ///
    /// Two phases, and the boundary between them is the whole point:
    ///
    /// 1. **preflight** — everything that can be refused is refused here, before a task id, a
    ///    reservation, a snapshot or a row exists. A refusal returns `refusal` and **no items**:
    ///    a half-created batch is how a retry ends up with two children.
    /// 2. **spawn each item, in order** — an item may still fail after preflight (the cap is
    ///    reached by an earlier item of the same batch, the pool is exhausted). That is allowed
    ///    and is **recorded per item**: `started` with its id, or `not_started` with the reason.
    ///    Nothing is silently dropped: the caller gets one entry per input, always.
    ///
    /// The write-conflict rule (two `isolated_write` items whose paths overlap) is enforced by
    /// `pet-tools`, which owns the JSON spelling of those paths; this phase re-checks the shape
    /// (counts, duplicates, empty brief, ready roles) so a caller that bypasses the tool cannot
    /// start a batch the tool would have refused.
    pub async fn spawn_batch(
        self: &Arc<Self>,
        parent: &ParentScope,
        batch: BatchRequest,
    ) -> BatchOutcome {
        if let Some(reason) = self.preflight_batch(parent, &batch) {
            return BatchOutcome {
                refusal: Some(reason),
                items: Vec::new(),
            };
        }
        let shared = batch.shared;
        let mut items = Vec::with_capacity(batch.items.len());
        for (index, item) in batch.items.into_iter().enumerate() {
            let role_id = item.request.role_id.clone().unwrap_or_default();
            let brief = shared.narrowed_by(&item.brief);
            match self
                .spawn_with_brief(parent, item.request, Some(brief))
                .await
            {
                Ok(receipt) => {
                    let queued = receipt.status == "queued";
                    items.push(BatchItemOutcome {
                        index,
                        role_id,
                        task_id: Some(receipt.task_id),
                        started: !queued,
                        queued,
                        error: None,
                    })
                }
                Err(error) => items.push(BatchItemOutcome {
                    index,
                    role_id,
                    task_id: None,
                    started: false,
                    queued: false,
                    error: Some(error.to_string()),
                }),
            }
        }
        BatchOutcome {
            refusal: None,
            items,
        }
    }

    /// Everything a batch can be refused for **before any side effect**. `Some(reason)` = refuse
    /// the whole call; nothing has been created at that point.
    fn preflight_batch(&self, parent: &ParentScope, batch: &BatchRequest) -> Option<String> {
        let cap = self.child_cap();
        if cap == 0 {
            return Some("subtasks are off for this deployment (taskChildren = 0)".to_string());
        }
        if parent.depth >= MAX_DELEGATION_DEPTH {
            return Some(format!(
                "a child cannot start a batch: delegation depth {} is already the maximum ({MAX_DELEGATION_DEPTH})",
                parent.depth
            ));
        }
        // The tool refuses these first; repeating the two arithmetic ones here is cheap and
        // means a caller that goes straight to the service cannot start a shape the tool would
        // have refused.
        if batch.items.len() < 2 || batch.items.len() > 4 {
            return Some(format!(
                "a batch carries 2–4 jobs; this one has {}",
                batch.items.len()
            ));
        }
        if batch.shared.is_empty() {
            return Some(
                "the shared brief is empty: a batch needs a `goal` (and optionally constraints and acceptance) that every child works toward"
                    .to_string(),
            );
        }
        // The directory is a store read like any other: a read the store cannot answer refuses
        // the whole batch with the store's own sentence, instead of being read as "no school
        // configured" (every role would look unknown and the refusal would blame a setting).
        let mut fish = match self.fish_directory() {
            Ok(fish) => fish,
            Err(error) => return Some(error.to_string()),
        };
        let mut seen: Vec<(String, String)> = Vec::new();
        for (index, item) in batch.items.iter().enumerate() {
            if item.request.task.trim().is_empty() {
                return Some(format!("tasks[{index}] has no job description"));
            }
            let role_id = item
                .request
                .role_id
                .as_deref()
                .unwrap_or("")
                .trim()
                .to_string();
            if role_id.is_empty() {
                return Some(format!(
                    "tasks[{index}] names no `roleId`: a batch is split across roles"
                ));
            }
            if let Err(error) = fish.ready_role(&role_id) {
                return Some(format!("tasks[{index}]: {error}"));
            }
            let pair = (role_id, item.request.task.trim().to_string());
            if seen.contains(&pair) {
                return Some(format!(
                    "tasks[{index}] repeats the previous role+job pair; two identical jobs on one role are one job"
                ));
            }
            seen.push(pair);
            if let Err(error) = self.narrow_paths(parent, &item.request.allowed_paths) {
                return Some(format!("tasks[{index}]: {error}"));
            }
        }
        None
    }

    /// The same spawn, carrying the **brief** a batch child shares with its siblings (F3
    /// Task 1). `spawn` is this with `None`, so the single-task path is byte-for-byte the
    /// behaviour it always had: no brief in the context, `NULL` in the row.
    pub async fn spawn_with_brief(
        self: &Arc<Self>,
        parent: &ParentScope,
        request: SpawnRequest,
        brief: Option<ChildBrief>,
    ) -> Result<SpawnReceipt, TaskError> {
        let cap = self.child_cap();
        if cap == 0 {
            return Err(TaskError::SubtasksOff);
        }
        if parent.depth >= MAX_DELEGATION_DEPTH {
            return Err(TaskError::DepthExhausted {
                depth: parent.depth,
                max: MAX_DELEGATION_DEPTH,
            });
        }
        if request.task.trim().is_empty() {
            return Err(TaskError::EmptyInstruction);
        }
        // F2: the role directory is read **before** anything is created. A refused role must
        // leave no task id, no reservation, no workspace snapshot and no durable row — a
        // refusal that half-spawned is how a retry ends up with two children. A directory the
        // store cannot answer is that same refusal, with the store's own sentence.
        let mut fish = self.fish_directory()?;
        let role = match request.role_id.as_deref().map(str::trim) {
            None | Some("") => None,
            Some(role_id) => Some(fish.ready_role(role_id)?),
        };
        // One `pin()` per spawn, taken **before** any side effect: the identity below and the
        // future further down are the same object, so a `set_parts` cannot split them.
        //
        // A role child is built **here**, from this spawn's directory snapshot — a role whose
        // connection has no key, or whose model declares no window, is refused before a task id
        // exists.
        let spawn_facts = ChildSpawnFacts {
            snapshot: None,
            role_id: role.as_ref().map(|role| role.role_id.clone()),
            role_model: role
                .as_ref()
                .map(|role| (role.connection_id.clone(), role.model_id.clone())),
            connections: fish.connections.clone(),
        };
        // The runner answers with the refusal it can justify (a role child says which role and
        // why), so this only has to stop the spawn.
        let plan = self.runner.pin(&spawn_facts)?;
        let identity = {
            let running = plan.as_ref().and_then(|plan| plan.identity());
            let model_id = running
                .as_ref()
                .map(|identity| identity.model_id.clone())
                .unwrap_or_default();
            // The plan may know its own connection (a role child built its provider from one);
            // otherwise the directory answers by model id, uniquely or not at all.
            let located = running
                .as_ref()
                .and_then(
                    |identity| match (&identity.connection_id, &identity.protocol) {
                        (Some(connection), Some(protocol)) => {
                            Some((connection.clone(), protocol.clone()))
                        }
                        _ => None,
                    },
                )
                .or_else(|| fish.locate_model(&model_id));
            TaskIdentity {
                role_id: role.as_ref().map(|role| role.role_id.clone()),
                role_name: role.as_ref().map(|role| role.name.clone()),
                role_kind: role.as_ref().map(|role| role.kind.clone()),
                role_connection_id: role.as_ref().map(|role| role.connection_id.clone()),
                role_model_id: role.as_ref().map(|role| role.model_id.clone()),
                provider: running
                    .as_ref()
                    .map(|identity| identity.provider.clone())
                    .filter(|provider| !provider.is_empty()),
                connection_id: located.as_ref().map(|(connection, _)| connection.clone()),
                model_id: Some(model_id).filter(|model| !model.is_empty()),
                protocol: located
                    .map(|(_, protocol)| protocol)
                    .filter(|text| !text.is_empty()),
                config_revision: fish.revision,
            }
        };
        let allowed_paths = self.narrow_paths(parent, &request.allowed_paths)?;
        // Resolved before anything is reserved: the numbers this returns are the ones the
        // receipt states, the child's system section quotes and the enforcement uses. The
        // parent turn's **effective** wall clock is part of that resolution — a child of a
        // turn bounded by a stated number cannot be told it has no total.
        let parent_wall_clock_ms = {
            let parents = self.parents.lock().expect("task state");
            parents
                .get(&parent.parent_turn_id)
                .and_then(|state| state.explicit_wall_clock_ms)
        };
        let limits = ChildLimits::resolve_with_parent(
            &request.budget,
            request.deadline_ms,
            parent_wall_clock_ms,
        );
        // F3B Task C1: `detach` is authorized by the user opening the fish school, and by
        // nothing else. Refused here — before a task id, a reservation, a snapshot or a row — so
        // a caller that asked for background work it is not allowed to have has nothing to clean
        // up, and the answer says what would make it allowed.
        if request.detach && !fish.enabled {
            return Err(TaskError::DetachNotAuthorized);
        }
        let detached = request.detach;
        let task_id = self.next_task_id();
        let child_session_id = namespaced_child_id("session", &parent.parent_session_id, &task_id);
        let child_branch_id = namespaced_child_id("branch", &child_session_id, &task_id);
        let workspace_mode = request.workspace_mode;

        // Workspace preparation happens before any state changes, so a snapshot failure cannot
        // leave a reservation held for a child that never ran.
        let base = Arc::new(file_shas(&parent.workspace_root));
        let base_digest = tree_digest(&parent.workspace_root);
        let workspace_root = if workspace_mode.may_write() {
            let isolated = child_workspace(&self.root, &task_id);
            let _ = std::fs::remove_dir_all(&isolated);
            snapshot_tree(&parent.workspace_root, &isolated).map_err(|error| {
                TaskError::Store(format!("the child's snapshot could not be taken: {error}"))
            })?;
            isolated
        } else {
            parent.workspace_root.clone()
        };

        let (granted, pool, child_state, done_tx) = {
            let mut parents = self.parents.lock().expect("task state");
            let state = self
                .parent_state(
                    &mut parents,
                    &parent.parent_turn_id,
                    parent.workspace_root.clone(),
                    parent.request_bound,
                )
                .map_err(TaskError::Store)?;
            state.workspace_root = parent.workspace_root.clone();
            if !state.dispatch_open {
                return Err(TaskError::ParentCancelled {
                    parent_turn_id: parent.parent_turn_id.clone(),
                });
            }
            // The turn already delivered: its kept queue may still be admitting detached
            // children, but a **new** spawn is work nobody asked for.
            if state.parent_finished {
                return Err(TaskError::ParentFinished {
                    parent_turn_id: parent.parent_turn_id.clone(),
                });
            }
            let running = state
                .children
                .values()
                .filter(|slot| slot.state.phase == ChildPhase::Running)
                .count();
            if running >= cap {
                // F3 Task 2: the cap is a **gate in front of starting work**, not a refusal.
                // The child is queued: durable row first (`state: "queued"`), then the slot, and
                // **no budget reservation** — a child that has not run must not take requests
                // out of the pool. `admit_next` starts it when a slot frees.
                let now = pet_kernel::time::now_rfc3339_millis();
                let brief_json = brief
                    .as_ref()
                    .map(|brief| serde_json::to_string(brief).unwrap_or_default());
                if let Some(store) = &self.store {
                    let row = TaskChildRow {
                        task_id: task_id.clone(),
                        parent_turn_id: parent.parent_turn_id.clone(),
                        parent_session_id: parent.parent_session_id.clone(),
                        child_session_id: child_session_id.clone(),
                        workspace_mode: workspace_mode.as_str().to_string(),
                        allowed_paths: allowed_paths.clone(),
                        // Nothing is reserved for a child that has not started.
                        reserved_requests: 0,
                        state: "queued".to_string(),
                        created_at: now.clone(),
                        updated_at: now,
                        role_id: identity.role_id.clone(),
                        role_name: identity.role_name.clone(),
                        role_kind: identity.role_kind.clone(),
                        role_model_connection_id: identity.role_connection_id.clone(),
                        role_model_id: identity.role_model_id.clone(),
                        model_provider: identity.provider.clone(),
                        model_connection_id: identity.connection_id.clone(),
                        model_id: identity.model_id.clone(),
                        model_protocol: identity.protocol.clone(),
                        config_revision: identity.config_revision,
                        brief: brief_json,
                        exec_snapshot: self
                            .exec_snapshot(&fish, &identity)
                            .and_then(|snapshot| serde_json::to_string(&snapshot).ok()),
                        detached,
                        wall_clock_ms: Some(limits.wall_clock_ms),
                        tool_time_ms: Some(limits.tool_time_ms()),
                    };
                    if let Err(error) = store.task_record_spawn(row) {
                        // The isolated copy was taken above; a child that never runs must not
                        // leave a tree behind. (It is retaken when the child is admitted.)
                        if workspace_mode.may_write() {
                            let _ = std::fs::remove_dir_all(&workspace_root);
                        }
                        return Err(TaskError::Store(error.to_string()));
                    }
                    // Queued is still this process' work: nobody else may settle its row as a
                    // leftover while this service is the one that will admit it.
                    store.task_live_register(&task_id);
                }
                state.children.insert(
                    task_id.clone(),
                    ChildSlot {
                        state: ChildState {
                            task_id: task_id.clone(),
                            parent_turn_id: parent.parent_turn_id.clone(),
                            parent_session_id: parent.parent_session_id.clone(),
                            child_session_id: child_session_id.clone(),
                            workspace_mode,
                            phase: ChildPhase::Queued,
                            reserved_requests: 0,
                            wall_clock_ms: limits.wall_clock_ms,
                            tool_time_ms: limits.tool_time_ms(),
                            result: None,
                        },
                        identity: identity.clone(),
                        cancel: CancelToken::new(),
                        limits: limits.clone(),
                        done: None,
                        consumed: false,
                        progress_note: None,
                        progress_total: 0,
                        progress_at_ms: 0,
                        child_branch_id: child_branch_id.clone(),
                        allowed_paths: allowed_paths.clone(),
                        runs: 0,
                        detached,
                        run_generation: pet_store::tasks::FIRST_RUN_GENERATION,
                        pending_settle: None,
                        settle_in_flight: false,
                        queued: Some(Box::new(QueuedChild {
                            scope: ParentScope {
                                parent_turn_id: parent.parent_turn_id.clone(),
                                parent_session_id: parent.parent_session_id.clone(),
                                depth: parent.depth,
                                workspace_root: parent.workspace_root.clone(),
                                parent_scope_roots: parent.parent_scope_roots.clone(),
                                request_bound: parent.request_bound,
                            },
                            request: request.clone(),
                            brief: brief.clone(),
                            limits: limits.clone(),
                            allowed_paths: allowed_paths.clone(),
                            child_branch_id: child_branch_id.clone(),
                            plan,
                        })),
                    },
                );
                state.queue.push_back(task_id.clone());
                let ahead = state.queue.len().saturating_sub(1);
                state.events.push(TaskEvent::new(
                    TaskEventKind::Spawned,
                    task_id.clone(),
                    parent.parent_turn_id.clone(),
                    child_session_id.clone(),
                    0,
                    0,
                    Some(format!(
                        "queued · {} child(ren) already running (cap {cap}) · {ahead} job(s) ahead \
                         in this queue; it starts when a slot frees",
                        running
                    )),
                ));
                // The isolated copy is retaken at admission: a queued child must not hold a tree.
                if workspace_mode.may_write() {
                    let _ = std::fs::remove_dir_all(&workspace_root);
                }
                return Ok(SpawnReceipt {
                    task_id,
                    status: "queued".to_string(),
                    child_session_id,
                    granted_requests: 0,
                    wall_clock_ms: limits.wall_clock_ms,
                    wall_clock_unlimited: limits.wall_clock_is_unlimited(),
                    tool_time_ms: limits.tool_time_ms(),
                    tool_time_unlimited: limits.tool_time_is_unlimited(),
                });
            }
            let granted = state
                .pool
                .lock()
                .expect("budget pool")
                .reserve(&task_id, request.budget.model_requests.max(1))
                .map_err(TaskError::Budget)?;
            // F3 Task 1 复审（Important）：**先写 durable，再成为"活着的一胎"**。
            //
            // 改前是先插内存、先推 `Spawned`、先预留，然后才写库；写库失败直接 `return Err`
            // —— 于是一次批量回执说"这一项没起"，内存里却留着一胎 `Running` 和它占的预算，
            // runner 也可能被叫起来。现在顺序反过来：写不进去就把这次预留退回去、把刚拍好的
            // 隔离快照删掉、返回，**内存里什么都没有**（没有 slot、没有事件、没有活状态）。
            //
            // 锁在这一段里是持着的：store 的写发生在它自己的 writer 线程上，不会回头拿这把锁，
            // 所以这里不会死锁，而"预留 + 写库 + 插入"因此是一个原子步骤，不需要第二次容量检查。
            if let Some(store) = &self.store {
                let now = pet_kernel::time::now_rfc3339_millis();
                let row = TaskChildRow {
                    task_id: task_id.clone(),
                    parent_turn_id: parent.parent_turn_id.clone(),
                    parent_session_id: parent.parent_session_id.clone(),
                    child_session_id: child_session_id.clone(),
                    workspace_mode: workspace_mode.as_str().to_string(),
                    allowed_paths: allowed_paths.clone(),
                    reserved_requests: granted,
                    state: "running".to_string(),
                    created_at: now.clone(),
                    updated_at: now,
                    role_id: identity.role_id.clone(),
                    role_name: identity.role_name.clone(),
                    role_kind: identity.role_kind.clone(),
                    role_model_connection_id: identity.role_connection_id.clone(),
                    role_model_id: identity.role_model_id.clone(),
                    model_provider: identity.provider.clone(),
                    model_connection_id: identity.connection_id.clone(),
                    model_id: identity.model_id.clone(),
                    model_protocol: identity.protocol.clone(),
                    config_revision: identity.config_revision,
                    // F3 Task 1: what this child was told it is part of. Serialised once, so
                    // the row and the running context cannot disagree.
                    brief: brief
                        .as_ref()
                        .map(|brief| serde_json::to_string(brief).unwrap_or_default()),
                    exec_snapshot: self
                        .exec_snapshot(&fish, &identity)
                        .and_then(|snapshot| serde_json::to_string(&snapshot).ok()),
                    detached,
                    wall_clock_ms: Some(limits.wall_clock_ms),
                    tool_time_ms: Some(limits.tool_time_ms()),
                };
                if let Err(error) = store.task_record_spawn(row) {
                    state.pool.lock().expect("budget pool").refund(&task_id);
                    if workspace_mode.may_write() {
                        let _ = std::fs::remove_dir_all(&workspace_root);
                    }
                    return Err(TaskError::Store(error.to_string()));
                }
                // The child runs here, so its row is this process' work: a recovery pass must not
                // read it as a previous process' leftover.
                store.task_live_register(&task_id);
            }
            let child_state = ChildState {
                task_id: task_id.clone(),
                parent_turn_id: parent.parent_turn_id.clone(),
                parent_session_id: parent.parent_session_id.clone(),
                child_session_id: child_session_id.clone(),
                workspace_mode,
                phase: ChildPhase::Running,
                reserved_requests: granted,
                wall_clock_ms: limits.wall_clock_ms,
                tool_time_ms: limits.tool_time_ms(),
                result: None,
            };
            let (done_tx, done_rx) = tokio::sync::oneshot::channel();
            state.children.insert(
                task_id.clone(),
                ChildSlot {
                    state: child_state.clone(),
                    identity: identity.clone(),
                    cancel: CancelToken::new(),
                    limits: limits.clone(),
                    done: Some(done_rx),
                    consumed: false,
                    progress_note: None,
                    progress_total: 0,
                    progress_at_ms: 0,
                    queued: None,
                    child_branch_id: child_branch_id.clone(),
                    allowed_paths: allowed_paths.clone(),
                    runs: 1,
                    detached,
                    run_generation: pet_store::tasks::FIRST_RUN_GENERATION,
                    pending_settle: None,
                    settle_in_flight: false,
                },
            );
            state.events.push(TaskEvent::new(
                TaskEventKind::Spawned,
                task_id.clone(),
                parent.parent_turn_id.clone(),
                child_session_id.clone(),
                0,
                granted,
                Some(format!(
                    "{} · {} request(s) reserved · {} · {}",
                    workspace_mode.as_str(),
                    granted,
                    wall_clock_note(&limits),
                    tool_time_note(&limits)
                )),
            ));
            (granted, Arc::clone(&state.pool), child_state, done_tx)
        };
        let _ = &child_state;

        let ctx = ChildRunContext {
            task_id: task_id.clone(),
            parent_turn_id: parent.parent_turn_id.clone(),
            child_session_id: child_session_id.clone(),
            child_branch_id,
            instruction: request.task.clone(),
            workspace_mode,
            workspace_root,
            allowed_paths,
            granted_requests: granted,
            limits: limits.clone(),
            brief: brief.clone(),
            base_digest: base_digest.clone(),
            base,
            pool: Arc::clone(&pool),
            processes: Arc::clone(&self.processes),
            run_index: 0,
        };
        self.launch(&parent.parent_turn_id, plan, ctx, done_tx);

        Ok(SpawnReceipt {
            task_id,
            status: "spawned".to_string(),
            child_session_id,
            granted_requests: granted,
            wall_clock_ms: limits.wall_clock_ms,
            wall_clock_unlimited: limits.wall_clock_is_unlimited(),
            tool_time_ms: limits.tool_time_ms(),
            tool_time_unlimited: limits.tool_time_is_unlimited(),
        })
    }

    /// Start one **already admitted** child: build its run from the pinned plan and spawn it.
    ///
    /// Everything that must happen before a child exists (the checks, the durable row, the
    /// reservation) stays with the caller; this is only "run it, settle it, then let the next
    /// queued child in". Both `spawn_with_brief` and `admit_next` go through it, so a queued
    /// child and an immediately started one cannot diverge in deadline, cancel, settle or
    /// announcement behaviour.
    fn launch(
        self: &Arc<Self>,
        parent_turn_id: &str,
        plan: Option<Box<dyn ChildPlan>>,
        ctx: ChildRunContext,
        done_tx: tokio::sync::oneshot::Sender<()>,
    ) {
        let task_id = ctx.task_id.clone();
        let limits = ctx.limits.clone();
        let base_digest = ctx.base_digest.clone();
        let cancel = self
            .parents
            .lock()
            .expect("task state")
            .get(parent_turn_id)
            .and_then(|state| state.children.get(&task_id))
            .map(|slot| slot.cancel.clone())
            .expect("the child was just inserted");
        let parent_turn_id = parent_turn_id.to_string();
        let service = Arc::clone(self);
        let child_cancel = cancel.clone();
        let settle_task = task_id.clone();
        let settle_base = base_digest.clone();
        let settle_limits = limits.clone();
        tokio::spawn(async move {
            // The deadline is enforced **here**, from outside the runner, and not by asking
            // the runner to honour it: a runner that hangs is exactly the case a deadline is
            // for, so the bound cannot live inside the thing it bounds (§8.3).
            //
            // The run comes from the plan pinned at spawn when there is one — the same object
            // the row's identity came from (`ChildPlan`). Only a runner that pins nothing falls
            // back to `runner.run`, and such a runner records no identity either.
            let run = {
                // Cloned **for the future only**: the deadline path below still needs the
                // token, so the run cannot take the task's own copy.
                let run_cancel = child_cancel.clone();
                let runner = Arc::clone(&service);
                async move {
                    match plan {
                        Some(plan) => plan.into_run(ctx, run_cancel).await,
                        None => runner.runner.run(ctx, run_cancel).await,
                    }
                }
            };
            let capture = pet_loop::InterruptedUsage::default();
            let finished = match settle_limits.wall_clock() {
                // A stated bound is enforced from outside, exactly as before.
                Some(wall_clock) => match tokio::time::Instant::now().checked_add(wall_clock) {
                    Some(deadline) => {
                        let run = capture.scope(run);
                        tokio::pin!(run);
                        tokio::select! {
                            biased;
                            _ = tokio::time::sleep_until(deadline) => None,
                            outcome = &mut run => Some(outcome),
                        }
                    }
                    // A stated bound beyond what the clock can represent has no practical
                    // deadline to arm; the loop still reads the stated number, and the request
                    // cap / tool idle bound still apply. Inventing a shorter timer here would be
                    // the silent cap this branch exists to avoid.
                    None => {
                        let run = capture.scope(run);
                        Some(run.await)
                    }
                },
                // No stated bound: there is no timer to arm. The child is still bounded by its
                // own progress/stall ceilings, the shared request pool and the parent's cancel
                // scope; inventing a total here is the bug this branch removes.
                None => {
                    let run = capture.scope(run);
                    Some(run.await)
                }
            }; // Drop the runner (and its in-flight request guard) before taking the snapshot.
            let hard_deadline = finished.is_none();
            let outcome = match finished {
                Some(outcome) => outcome,
                None => {
                    // Stop the child's own work first — politely, with a reason the token
                    // records — then end every process it registered, because a dropped future
                    // is not a stopped process tree.
                    child_cancel.cancel(
                        CANCEL_REASON_DEADLINE,
                        &pet_kernel::time::now_rfc3339_millis(),
                    );
                    let survivors = service.processes.terminate(Some(&settle_task));
                    ChildRunOutcome::failed(deadline_report(
                        settle_limits.wall_clock_ms,
                        &survivors,
                    ))
                }
            };
            service.settle_with_deadline_usage(
                &settle_task,
                outcome,
                &child_cancel,
                &settle_limits,
                None,
                &settle_base,
                capture.terminal_usage().filter(|_| hard_deadline),
            );
            // F3 Task 2: the slot this child held is free — admit the next queued child
            // **after** its result is recorded (so the queue never sees a half-settled child)
            // and before the waiter is told (so a caller that wakes up can already see the next
            // one running).
            service.admit_next(&parent_turn_id);
            // Announced last: a waiter that wakes up sees a recorded result, not a phase that is
            // about to become terminal.
            let _ = done_tx.send(());
        });
    }

    /// Continue a **terminal** child on its own identity (F3 Task 2).
    ///
    /// What a resume is, and what it is not:
    ///
    /// * it continues **that** child: same `child_session_id` and `child_branch_id` (so the model
    ///   still holds what it already did), same role/model/connection/provider identity snapshot,
    ///   same durable brief, and the same **request** account — the pool's `spent_by` is keyed by
    ///   the task id and a resume never clears it;
    /// * time is **per run**: the new run arms its own wall clock from the child's resolved
    ///   limits and starts the tool clock fresh (the tool *log* stays as history). The previous
    ///   run's cancel token is not reused either — a child that ended at a deadline or was
    ///   stopped is resumed into a new scope, not into a scope that is already cancelled;
    /// * `prompt` is the new instruction: it becomes this run's instruction, it does not replace
    ///   the child's history;
    /// * it takes a **slot**: with every slot busy the resume joins the same FIFO and starts when
    ///   one frees (`status: "queued"`). It never bypasses the cap;
    /// * it is refused when the child is still running or queued (one job must not run twice) and
    ///   when its outcome is `unknown` (nobody can prove the side effects did not already land).
    ///
    /// The identity comes from the **row written at spawn**, so renaming the role or pointing a
    /// different model at it afterwards does not change what this child runs: the only thing read
    /// from today's directory is the endpoint the connection id resolves to.
    pub async fn resume_child(
        self: &Arc<Self>,
        parent_turn_id: &str,
        parent_session_id: &str,
        task_id: &str,
        prompt: &str,
    ) -> Result<ResumeReceipt, TaskError> {
        let prompt = prompt.trim().to_string();
        if prompt.is_empty() {
            return Err(TaskError::EmptyInstruction);
        }
        // A child this process no longer holds (a restart) is still answered honestly: the
        // durable row says what it was left as, and an `unknown` one must never be re-run.
        let child = match self.child_of(parent_turn_id, parent_session_id, task_id) {
            Ok(child) => child,
            Err(error @ TaskError::UnknownTask(_)) => {
                // A row this process does not hold can still be **named** (the user may resume a
                // task from the list, and after a restart that is the only way to reach one). The
                // answer has to be the real reason, in this order: a record this process could not
                // read at all, a record with no such row, an unknown outcome, no execution
                // snapshot (it predates that column), an incomplete one, a row that still looks
                // live, and — the case a restart actually hits — an intact terminal row whose
                // *other* half, the in-process slot, is gone.
                //
                // Nothing is rehydrated from the row on any of these paths: rebuilding a slot out
                // of a row would start a second job on top of writes that may already be on disk.
                //
                // **Ownership comes first.** The row is reachable by turn id, and its state
                // belongs to the conversation that spawned it: answering with a reason built from
                // that state would tell a caller in another session what another conversation's
                // child is doing. The answer for them is "not your child", and it names nothing
                // but the ids they already supplied.
                //
                // A record this process cannot **read** is not an absent one: the answer there is
                // the store's own failure, never `UnknownTask` (Astra Important — folding the two
                // together made a storage fault sound like a fact about the child).
                let row = match self.durable_row_of(parent_turn_id, task_id) {
                    Ok(row) => row,
                    Err(store_error) => return Err(store_read_failure(&store_error)),
                };
                let Some(row) = row else {
                    return Err(error);
                };
                if !row.parent_session_id.is_empty() && row.parent_session_id != parent_session_id {
                    return Err(TaskError::NotYourChild {
                        task_id: task_id.to_string(),
                        parent_turn_id: row.parent_turn_id.clone(),
                    });
                }
                let state = row.state.clone();
                if state == "unknown" {
                    return Err(TaskError::NotResumable {
                        task_id: task_id.to_string(),
                        reason: "its outcome is unknown (the previous process was killed while it ran), and this process does not hold its context either — re-running it could apply the same writes twice"
                            .to_string(),
                    });
                }
                return match self.durable_exec_snapshot(parent_turn_id, task_id) {
                    Err(store_error) => Err(store_read_failure(&store_error)),
                    Ok(None) => Err(TaskError::NotResumable {
                        task_id: task_id.to_string(),
                        reason: "its row has no execution snapshot (it predates that column); rebuilding one from today's configuration would be a guess"
                            .to_string(),
                    }),
                    Ok(Some(snapshot)) if !snapshot.is_executable() => Err(TaskError::NotResumable {
                        task_id: task_id.to_string(),
                        reason: "its execution snapshot is incomplete (no protocol, endpoint or \
                                 limits on record), and rebuilding it from today's configuration \
                                 would change what this child runs as"
                            .to_string(),
                    }),
                    // Still live in the record and not held here: whoever runs it is somewhere
                    // this process cannot see, so a resume would be a second job on the same id.
                    Ok(Some(_)) if matches!(state.as_str(), "spawned" | "queued" | "running") => {
                        Err(TaskError::NotResumable {
                            task_id: task_id.to_string(),
                            reason: format!(
                                "its row still says `{state}` and this process does not hold it, \
                                 so the work may still be in flight somewhere else — one job must \
                                 not run twice"
                            ),
                        })
                    }
                    // The row is intact and terminal: what is missing is the live slot a resume
                    // continues (the parent turn's queue and pinned plan, the pool it spends). That
                    // is not rebuilt from a row, and pretending the child is unknown would be a
                    // second lie — the record says exactly what it was left as.
                    Ok(Some(_)) => Err(TaskError::NotResumable {
                        task_id: task_id.to_string(),
                        reason: format!(
                            "it is `{state}` in the durable record with a usable execution \
                             snapshot, but this process does not hold it: a resume continues the \
                             live slot it was accepted with (parent turn, queue, pinned plan, \
                             budget pool), and that state is not rebuilt from the row"
                        ),
                    }),
                };
            }
            Err(other) => return Err(other),
        };
        if !child.phase.is_terminal() {
            return Err(TaskError::NotResumable {
                task_id: task_id.to_string(),
                reason: format!(
                    "it is still `{}`, and one job must not run twice — wait for it to finish",
                    child.phase.as_str()
                ),
            });
        }
        if child.phase == ChildPhase::Unknown {
            return Err(TaskError::NotResumable {
                task_id: task_id.to_string(),
                reason: "its outcome is unknown (a restart, or a kill in the window where the side effects cannot be proven), so re-running it could apply the same writes twice"
                    .to_string(),
            });
        }
        // The snapshot this run must reuse, and whether the turn can still start work at all.
        let (scope, identity, limits, branch, allowed, mode, session_id) = {
            let mut parents = self.parents.lock().expect("task state");
            let Some(state) = parents.get_mut(parent_turn_id) else {
                return Err(TaskError::UnknownTask(task_id.to_string()));
            };
            if !state.dispatch_open || state.parent_finished {
                return Err(TaskError::NotResumable {
                    task_id: task_id.to_string(),
                    reason:
                        "the parent turn has already ended: nothing can be started for it any more"
                            .to_string(),
                });
            }
            let request_bound = state.pool.lock().expect("budget pool").bound();
            let Some(slot) = state.children.get_mut(task_id) else {
                return Err(TaskError::UnknownTask(task_id.to_string()));
            };
            (
                ParentScope {
                    parent_turn_id: child.parent_turn_id.clone(),
                    parent_session_id: child.parent_session_id.clone(),
                    depth: 0,
                    workspace_root: state.workspace_root.clone(),
                    parent_scope_roots: Vec::new(),
                    request_bound,
                },
                slot.identity.clone(),
                slot.limits.clone(),
                slot.child_branch_id.clone(),
                slot.allowed_paths.clone(),
                slot.state.workspace_mode,
                slot.state.child_session_id.clone(),
            )
        };
        // The brief is the **durable** one written at spawn: a resume keeps the shared goal it
        // was accepted under, even if the batch that started it is long gone. A brief that cannot
        // be read back is not "this child had none" — see [`TaskService::durable_brief`].
        let brief = self.durable_brief(parent_turn_id, task_id)?;
        // F3 Task 2 (review follow-up): the **execution target** comes from the same row. A row
        // written before this column existed has no snapshot, and rebuilding it from today's
        // directory would be a guess about what the child runs as — so it is refused here.
        let snapshot = match self.durable_exec_snapshot(parent_turn_id, task_id) {
            Ok(Some(snapshot)) if snapshot.is_executable() => Some(snapshot),
            Ok(Some(_)) => {
                return Err(TaskError::NotResumable {
                    task_id: task_id.to_string(),
                    reason: "its execution snapshot is incomplete (no protocol, endpoint or \
                             limits on record), and rebuilding it from today's configuration \
                             would change what this child runs as"
                        .to_string(),
                });
            }
            Ok(None) => {
                return Err(TaskError::NotResumable {
                    task_id: task_id.to_string(),
                    reason: "its row has no execution snapshot (it predates that column); \
                             rebuilding one from today's configuration would be a guess"
                        .to_string(),
                });
            }
            // A snapshot this process could not read is not a missing one: the guess the refusal
            // is about was never needed, because the record was never answered.
            Err(store_error) => return Err(store_read_failure(&store_error)),
        };
        // A row from before run generations has no provable run number: its earlier outcome sits
        // at revision 1, and a new run admitted from `0` would write at that same key — the store
        // refuses the collision, so the honest answer is a refusal *here*, before anything is
        // queued. Compatibility decision: no fabricated generation, no "safe" resume.
        //
        // Only a generation that was **read** can be refused on: a failed read is the store's
        // answer, not "this row has no run number" (Astra).
        match self.durable_generation(task_id) {
            Ok(Some(0)) => {
                return Err(TaskError::NotResumable {
                    task_id: task_id.to_string(),
                    reason:
                        "its row predates run generations, so the run a new outcome belongs to \
                             cannot be told apart from the one already recorded (both would be \
                             revision 1); it is not resumed on a guess"
                            .to_string(),
                });
            }
            Ok(_) => {}
            Err(store_error) => return Err(store_error),
        }
        // The plan is pinned **again** from the snapshot: role/model/connection come from the
        // row, the endpoint from today's directory (infrastructure, not "brain"). A directory
        // the store cannot answer is not an empty one: the resume is refused here, before the
        // child is queued and before anything is spent.
        let fish = self.fish_directory()?;
        let role_model = match (&identity.role_connection_id, &identity.role_model_id) {
            (Some(connection), Some(model)) => Some((connection.clone(), model.clone())),
            _ => None,
        };
        let plan = self.runner.pin(&ChildSpawnFacts {
            snapshot: snapshot.clone(),
            role_id: identity.role_id.clone(),
            role_model,
            connections: fish.connections.clone(),
        })?;
        let payload = QueuedChild {
            scope,
            request: SpawnRequest {
                task: prompt,
                workspace_mode: mode,
                allowed_paths: allowed,
                // The same account, continued: the ask is what it was given last time.
                budget: TaskBudget::requests(child.reserved_requests.max(1)),
                deadline_ms: None,
                role_id: identity.role_id.clone(),
                // A resume continues the same child, so it keeps the flag it was spawned with:
                // a detached child that is resumed is still detached from the parent's end.
                detach: {
                    let parents = self.parents.lock().expect("task state");
                    parents
                        .get(parent_turn_id)
                        .and_then(|state| state.children.get(task_id))
                        .map(|slot| slot.detached)
                        .unwrap_or(false)
                },
            },
            brief,
            limits,
            allowed_paths: Vec::new(),
            child_branch_id: branch,
            plan,
        };
        let now = pet_kernel::time::now_rfc3339_millis();
        let runs_before;
        {
            let mut parents = self.parents.lock().expect("task state");
            let Some(state) = parents.get_mut(parent_turn_id) else {
                return Err(TaskError::UnknownTask(task_id.to_string()));
            };
            // Re-checked under the lock: the terminal test above ran before the durable reads
            // and the plan pin, and a concurrent cancel/resume must not be overwritten here.
            if !state.dispatch_open || state.parent_finished {
                return Err(TaskError::NotResumable {
                    task_id: task_id.to_string(),
                    reason:
                        "the parent turn has already ended: nothing can be started for it any more"
                            .to_string(),
                });
            }
            let Some(slot) = state.children.get_mut(task_id) else {
                return Err(TaskError::UnknownTask(task_id.to_string()));
            };
            if !slot.state.phase.is_terminal() || slot.state.phase == ChildPhase::Unknown {
                return Err(TaskError::NotResumable {
                    task_id: task_id.to_string(),
                    reason: format!(
                        "it is `{}` now, and one job must not run twice — nothing was resumed",
                        slot.state.phase.as_str()
                    ),
                });
            }
            // A queued resume is still a new run, and it owns its generation **before** it
            // waits. Otherwise a cancellation before admission would try to settle the previous
            // run's number: the row is still `settled` at that generation, the guarded settlement
            // matches nothing, and the child would sit `queued` for ever.
            // The durable pre-admission and the in-memory queue transition are one step: a
            // stop/end that took the lock first is seen here, and one that takes it after sees
            // the queued run at its own generation. The writer is a separate thread and never
            // calls back into this lock (`spawn` writes its own row under it already).
            if let Some(store) = &self.store {
                match store.task_begin_run_queued(task_id, slot.run_generation, &now) {
                    Ok(Some(generation)) => {
                        slot.run_generation = generation;
                        // A queued run is this process' work from here: a recovery pass must
                        // close a row only when no process is holding it.
                        store.task_live_register(task_id);
                    }
                    Ok(None) => {
                        return Err(TaskError::NotResumable {
                            task_id: task_id.to_string(),
                            reason: "its record is not the settled run this process holds any \
                                     more (its state or generation moved); nothing was resumed — \
                                     retry once its record is readable"
                                .to_string(),
                        })
                    }
                    Err(error) => return Err(TaskError::Store(error.to_string())),
                }
            } else {
                slot.run_generation = slot.run_generation.saturating_add(1);
            }
            // The new run owns its cancel scope and its time from before it queues: a stop that
            // lands while it waits must cancel *this* run, never the previous one.
            slot.cancel = CancelToken::new();
            slot.limits.tool.begin_run();
            // The previous outcome is history from here on: a new run must not be read as the
            // old result, and it reserves again from the same pool.
            slot.state.result = None;
            slot.state.reserved_requests = 0;
            slot.state.phase = ChildPhase::Queued;
            slot.consumed = false;
            runs_before = slot.runs;
            slot.queued = Some(Box::new(payload));
            state.queue.push_back(task_id.to_string());
        }
        // Same queue, same cap: a resume is a start, not a privilege.
        self.admit_next(parent_turn_id);
        let (phase, runs_after) = {
            let parents = self.parents.lock().expect("task state");
            match parents
                .get(parent_turn_id)
                .and_then(|state| state.children.get(task_id))
            {
                Some(slot) => (slot.state.phase, slot.runs),
                None => (ChildPhase::Queued, runs_before),
            }
        };
        if runs_after > runs_before {
            // It was admitted (and may already have finished on a fast runner): "running" is the
            // only status this answer has for a run that started.
            return Ok(ResumeReceipt {
                task_id: task_id.to_string(),
                status: "running".to_string(),
                child_session_id: session_id,
            });
        }
        if phase == ChildPhase::Queued {
            return Ok(ResumeReceipt {
                task_id: task_id.to_string(),
                status: "queued".to_string(),
                child_session_id: session_id,
            });
        }
        // Not admitted and not waiting: the run was settled before it could start (no pool room,
        // a workspace snapshot failure, or a stop that landed first). Saying "queued" here is how
        // a dead run looks pending; the record says what happened, and a later resume may try
        // again on a fresh generation.
        let reason = self
            .child(task_id)
            .and_then(|child| child.result)
            .map(|result| result.summary)
            .unwrap_or_else(|| "it settled before it started".to_string());
        Err(TaskError::NotResumable {
            task_id: task_id.to_string(),
            reason: format!(
                "the resumed run could not be started: {reason}. It is settled and can be \
                 resumed again"
            ),
        })
    }

    /// One child's durable row.
    ///
    /// `Ok(None)` is the **only** answer that means "there is no such row": a store that could
    /// not be read is an [`Err`], never `None`. Folding the two together made a storage failure
    /// answer as "there is no such task" — a fact the service never obtained (Astra, Important).
    /// A service without a store answers `Ok(None)`: no record exists to be read.
    ///
    /// Ownership is the row's `parent_session_id`, which is why the resume path reads the row
    /// itself instead of asking for single columns: a caller that names another conversation's
    /// turn must be refused **before** anything on that row is turned into an answer.
    fn durable_row_of(
        &self,
        parent_turn_id: &str,
        task_id: &str,
    ) -> Result<Option<TaskChildRow>, StoreError> {
        let Some(store) = self.store.as_ref() else {
            return Ok(None);
        };
        Ok(store
            .task_children(parent_turn_id)?
            .into_iter()
            .find(|row| row.task_id == task_id))
    }

    /// The **execution snapshot** of a child's durable row (`Ok(None)` = no row, or no snapshot).
    ///
    /// Same rule as [`TaskService::durable_row_of`]: only a record that was read can say it has
    /// no snapshot; a read that failed travels as the store's error.
    fn durable_exec_snapshot(
        &self,
        parent_turn_id: &str,
        task_id: &str,
    ) -> Result<Option<ExecSnapshot>, StoreError> {
        let Some(row) = self.durable_row_of(parent_turn_id, task_id)? else {
            return Ok(None);
        };
        Ok(row
            .exec_snapshot
            .and_then(|text| serde_json::from_str(&text).ok()))
    }

    /// The run a child's durable row describes (`Ok(None)` = no row, `Ok(Some(0))` = a row from
    /// before run generations existed).
    ///
    /// Same rule as [`TaskService::durable_row_of`]: only a record that was **read** can say
    /// which run it describes. A read that failed travels as the store's error, never as `None` —
    /// `None` means "nothing is on record", and the resume path decides "there is no generation to
    /// check" from it. Folding a storage fault into that answer let an unreadable record be resumed
    /// as if its run number had never existed (Astra).
    fn durable_generation(&self, task_id: &str) -> Result<Option<u64>, TaskError> {
        let Some(store) = self.store.as_ref() else {
            return Ok(None);
        };
        match store.task_generation(task_id) {
            Ok(generation) => Ok(generation),
            Err(store_error) => Err(store_read_failure(&store_error)),
        }
    }

    /// The execution target to freeze for one spawn (F3 Task 2).
    ///
    /// `identity` is what the plan says the child runs as; the endpoint, the protocol, the two
    /// limits, the authentication mode and the `facts` all come from the committed directory
    /// **at this moment** — the same document the provider was just built from, so a snapshot
    /// taken here and the provider that runs the child agree by construction. A child the
    /// directory cannot describe (a runner double, a model that is not listed) still gets a
    /// snapshot with its provider/model/protocol, and the
    /// missing pieces stay `None` — which makes `is_executable()` false and a later resume refuse
    /// instead of guessing.
    fn exec_snapshot(&self, fish: &FishDirectory, identity: &TaskIdentity) -> Option<ExecSnapshot> {
        let model_id = identity.model_id.clone()?;
        let connection_id = identity.connection_id.clone();
        let facts = connection_id
            .as_deref()
            .and_then(|wanted| {
                fish.connections
                    .get("connections")
                    .and_then(serde_json::Value::as_array)
                    .and_then(|rows| {
                        rows.iter().find(|row| {
                            row.get("connectionId").and_then(serde_json::Value::as_str)
                                == Some(wanted)
                        })
                    })
            })
            .and_then(|row| {
                row.get("models")
                    .and_then(serde_json::Value::as_array)
                    .and_then(|models| {
                        models.iter().find(|model| {
                            model.get("id").and_then(serde_json::Value::as_str)
                                == Some(model_id.as_str())
                        })
                    })
                    .map(|model| {
                        (
                            row.get("baseUrl")
                                .and_then(serde_json::Value::as_str)
                                .unwrap_or("")
                                .to_string(),
                            row.get("protocol")
                                .and_then(serde_json::Value::as_str)
                                .unwrap_or("")
                                .to_string(),
                            model
                                .get("facts")
                                .cloned()
                                .unwrap_or(serde_json::Value::Null),
                            // 认证方式与端点、协议同源：都是**这一条连接**在自己文档里说的一句
                            // 话。子进程要能续跑一条不认凭据的本机连接，这一格必须跟着冻结，
                            // 否则续跑会去要一把从来不存在的 key（`provider_for`）。
                            // 冻结的是**解析过的那一句**，而且 `bearer` 一概不写：那正是
                            // "没有这个字段 = bearer" 这条读则的另一半，所以带密钥的孩子
                            // 落盘的行与这一格存在之前逐字相同（见 `frozen_auth_mode`）。
                            crate::provider_factory::frozen_auth_mode(row),
                        )
                    })
            });
        let (base_url, protocol_from_doc, facts, auth_mode) = facts.unwrap_or_default();
        let limit = |key: &str| {
            facts
                .get(key)
                .map(|entry| entry.get("value").unwrap_or(entry))
                .and_then(serde_json::Value::as_u64)
                .filter(|value| *value > 0)
        };
        // The ceiling is resolved **here**, at spawn, so the row states the number the child
        // really ran under: a window-only entry yields the derived ceiling plus the flag that
        // says it was derived, and a resume reads both verbatim instead of re-deriving from
        // whatever the directory says by then (F3 Task 2).
        let declared_output = limit("maxOutputTokens");
        let context_window = limit("contextWindow");
        let max_output_tokens =
            declared_output.or_else(|| context_window.map(pet_providers::derived_output));
        Some(ExecSnapshot {
            provider: identity.provider.clone().unwrap_or_default(),
            // The role comes from the same durable row as the model: what the child ran as at
            // spawn, not what the directory says today.
            role_id: identity.role_id.clone(),
            connection_id,
            model_id,
            protocol: identity
                .protocol
                .clone()
                .filter(|text| !text.is_empty())
                .or_else(|| Some(protocol_from_doc).filter(|text| !text.is_empty())),
            base_url: Some(base_url).filter(|text| !text.is_empty()),
            context_window,
            max_output_tokens,
            output_derived: declared_output.is_none() && context_window.is_some(),
            auth_mode,
            facts,
        })
    }

    /// The brief a child was started with, read from its **durable** row (`Ok(None)` = no batch).
    ///
    /// The read and the decode are two ways this can fail to answer, and neither of them is this
    /// child's answer: `None` means "it was started on its own instruction", and a batch child
    /// resumed under no shared goal is a different job than the one it was accepted under. Both
    /// failures therefore travel as [`TaskError::StoreRead`], never as a missing brief (Astra).
    fn durable_brief(
        &self,
        parent_turn_id: &str,
        task_id: &str,
    ) -> Result<Option<ChildBrief>, TaskError> {
        let Some(store) = self.store.as_ref() else {
            return Ok(None);
        };
        let rows = match store.task_children(parent_turn_id) {
            Ok(rows) => rows,
            Err(store_error) => return Err(store_read_failure(&store_error)),
        };
        let Some(row) = rows.into_iter().find(|row| row.task_id == task_id) else {
            return Ok(None);
        };
        let Some(text) = row.brief else {
            return Ok(None);
        };
        serde_json::from_str(&text)
            .map(Some)
            .map_err(|error| TaskError::StoreRead {
                // The row is readable and holds a brief; what cannot be read is the brief itself. The
                // store's own code for data it cannot make sense of, because that is what this is.
                code: "storage_corrupt".to_string(),
                message: format!("the brief on record for {task_id} cannot be read: {error}"),
            })
    }

    /// Give one freed slot to the **next** queued child, in the order the parent asked.
    ///
    /// Called after a child settles (its slot is free) and after a cancel. The cap is re-read
    /// here on purpose: `taskChildren` is a gate in front of starting work, so a value saved
    /// while children are running takes effect on the **next** admission and never stops a
    /// child that is already running.
    fn admit_next(self: &Arc<Self>, parent_turn_id: &str) {
        let cap = self.child_cap();
        let next = {
            let mut parents = self.parents.lock().expect("task state");
            let Some(state) = parents.get_mut(parent_turn_id) else {
                return;
            };
            // A **stopped** turn admits nothing: `cancel_parent` closed dispatch and tripped
            // every token, so a late admission would be work the user already ended. A turn
            // that merely **ended** still admits its detached children — the queue the user's
            // school authorized lives exactly there until a slot frees. A plain child still
            // queued on a finished turn is closed by `end_turn`, never started here.
            if !state.dispatch_open {
                return;
            }
            let running = state
                .children
                .values()
                .filter(|slot| slot.state.phase == ChildPhase::Running)
                .count();
            if running >= cap {
                return;
            }
            // The first child that may start, in the order the parent asked for it. Skipped
            // entries stay in the queue (a plain child of a finished turn is settled by the
            // end-turn drain), so this never strands a slot on an entry it may not start.
            let children = &state.children;
            let position = state.queue.iter().position(|task_id| {
                children.get(task_id).is_some_and(|slot| {
                    slot.state.phase == ChildPhase::Queued
                        && slot.queued.is_some()
                        && (!state.parent_finished || slot.detached)
                })
            });
            let Some(position) = position else {
                return;
            };
            let task_id = state
                .queue
                .remove(position)
                .expect("the position was just found");
            let payload = state
                .children
                .get_mut(&task_id)
                .and_then(|slot| slot.queued.take());
            match payload {
                Some(payload) => Some((task_id, payload)),
                None => return,
            }
        };
        let Some((task_id, payload)) = next else {
            return;
        };
        if !self.admit_one(parent_turn_id, &task_id, *payload) {
            // The head could not start (no budget, or a store that refused). It has been
            // recorded as failed — try the one behind it rather than stalling the whole queue.
            self.admit_next(parent_turn_id);
        }
    }

    /// Start one queued child: reserve its requests, take its workspace, move the durable row
    /// from `queued` to `running`, then run it. `false` = it could not start (and has been
    /// settled with the reason, so nothing is left "queued" but dead).
    fn admit_one(
        self: &Arc<Self>,
        parent_turn_id: &str,
        task_id: &TaskId,
        payload: QueuedChild,
    ) -> bool {
        let asked = payload.request.budget.model_requests.max(1);
        // The reservation is taken under the same lock as the budget it charges, and that guard
        // is dropped before anything else happens: a settle must never run holding the
        // parent-state lock. (The store's writer is a thread of its own and never calls back
        // into this lock; `spawn` and the resume's durable pre-admission write under it.)
        let reservation = {
            let parents = self.parents.lock().expect("task state");
            match parents.get(parent_turn_id) {
                Some(state) => {
                    let mut pool = state.pool.lock().expect("budget pool");
                    Some(pool.reserve(task_id, asked))
                }
                None => None,
            }
        };
        let granted = match reservation {
            Some(result) => result,
            None => return false,
        };
        let granted = match granted {
            Ok(granted) => granted,
            Err(error) => {
                // `BudgetError` carries the two numbers and has no Display; say them.
                self.settle_without_running(
                    task_id,
                    ChildRunOutcome::failed(format!(
                        "this child was queued and could not start: the turn's request pool had \
                         no room for its {} request(s) ({} left)",
                        asked, error.available
                    )),
                );
                return false;
            }
        };
        // The workspace is taken **now**, not when the child was queued: the tree a child works
        // on is the one that exists when work starts.
        let base = Arc::new(file_shas(&payload.scope.workspace_root));
        let base_digest = tree_digest(&payload.scope.workspace_root);
        let workspace_root = if payload.request.workspace_mode.may_write() {
            let isolated = child_workspace(&self.root, task_id);
            let _ = std::fs::remove_dir_all(&isolated);
            match snapshot_tree(&payload.scope.workspace_root, &isolated) {
                Ok(()) => isolated,
                Err(error) => {
                    self.refund(parent_turn_id, task_id);
                    self.settle_without_running(
                        task_id,
                        ChildRunOutcome::failed(format!(
                            "this child was queued and its snapshot could not be taken: {error}"
                        )),
                    );
                    return false;
                }
            }
        } else {
            payload.scope.workspace_root.clone()
        };
        // The run this admission starts. A fresh queued spawn was written at run 1; a resume
        // already advanced the generation when it was accepted (`begin_run_queued`), so both
        // cases are `queued` at the generation the slot holds. The move is guarded by that
        // generation: an admission that lost a race with a newer run must not move it.
        if let Some(store) = &self.store {
            let now = pet_kernel::time::now_rfc3339_millis();
            let expected = {
                let parents = self.parents.lock().expect("task state");
                parents
                    .values()
                    .find_map(|state| state.children.get(task_id))
                    .map(|slot| slot.run_generation)
                    .unwrap_or(pet_store::tasks::FIRST_RUN_GENERATION)
            };
            match store.task_set_state_at_generation(task_id, expected, "running", &now) {
                Ok(true) => {
                    // The child is live here from this moment: a recovery pass in this process
                    // (or in a second service on the same store) must leave it alone.
                    store.task_live_register(task_id);
                }
                Ok(false) => {
                    // The row is not this run any more: a cancel settled it, or a newer resume
                    // moved it. Refund and leave the slot alone — settling here would write this
                    // run's outcome over somebody else's run.
                    self.refund(parent_turn_id, task_id);
                    if payload.request.workspace_mode.may_write() {
                        let _ = std::fs::remove_dir_all(&workspace_root);
                    }
                    return false;
                }
                Err(error) => {
                    self.refund(parent_turn_id, task_id);
                    if payload.request.workspace_mode.may_write() {
                        let _ = std::fs::remove_dir_all(&workspace_root);
                    }
                    self.settle_without_running(
                        task_id,
                        ChildRunOutcome::failed(format!(
                            "this child was queued and could not be marked as running: {error}. \
                             It was not started"
                        )),
                    );
                    return false;
                }
            }
        }
        let started = {
            let mut parents = self.parents.lock().expect("task state");
            match parents.get_mut(parent_turn_id) {
                Some(state) => match state.children.get_mut(task_id) {
                    // Only a child still waiting for a slot may start. A stop that settled it
                    // between the queue pop and here is not un-settled by a late admission.
                    Some(slot) if slot.state.phase == ChildPhase::Queued => {
                        // A resume brought its own cancel scope and time allowance when it was
                        // accepted, before it queued; nothing run-scoped is owed here. The tool
                        // **log** stays as history either way.
                        slot.state.phase = ChildPhase::Running;
                        slot.state.reserved_requests = granted;
                        // This run's ordinal: a fresh child starts at 0, a resumed one continues
                        // from there, and the run namespaces its turn/submission ids with it.
                        let run_index = slot.runs;
                        slot.runs = slot.runs.saturating_add(1);
                        let (done_tx, done_rx) = tokio::sync::oneshot::channel();
                        slot.done = Some(done_rx);
                        Some((
                            Arc::clone(&state.pool),
                            done_tx,
                            slot.state.child_session_id.clone(),
                            run_index,
                        ))
                    }
                    _ => None,
                },
                None => None,
            }
        };
        let Some((pool, done_tx, child_session_id, run_index)) = started else {
            self.refund(parent_turn_id, task_id);
            if payload.request.workspace_mode.may_write() {
                let _ = std::fs::remove_dir_all(&workspace_root);
            }
            return false;
        };
        let ctx = ChildRunContext {
            task_id: task_id.clone(),
            parent_turn_id: parent_turn_id.to_string(),
            child_session_id,
            child_branch_id: payload.child_branch_id,
            instruction: payload.request.task.clone(),
            workspace_mode: payload.request.workspace_mode,
            workspace_root,
            allowed_paths: payload.allowed_paths,
            granted_requests: granted,
            limits: payload.limits.clone(),
            brief: payload.brief,
            base_digest,
            base,
            pool,
            processes: Arc::clone(&self.processes),
            run_index,
        };
        self.launch(parent_turn_id, payload.plan, ctx, done_tx);
        true
    }

    /// Records a queued child that will never run. Nothing started, so there is no base tree to
    /// compare against — and the summary says exactly that.
    fn settle_without_running(&self, task_id: &TaskId, outcome: ChildRunOutcome) {
        let (token, limits) = {
            let parents = self.parents.lock().expect("task state");
            match parents
                .values()
                .find_map(|state| state.children.get(task_id))
            {
                Some(slot) => (slot.cancel.clone(), slot.limits.clone()),
                None => return,
            }
        };
        self.settle(task_id, outcome, &token, &limits, None, "");
    }

    /// Gives a reservation back to the turn's pool (a queued child that could not start).
    fn refund(&self, parent_turn_id: &str, task_id: &TaskId) {
        let parents = self.parents.lock().expect("task state");
        if let Some(state) = parents.get(parent_turn_id) {
            state.pool.lock().expect("budget pool").refund(task_id);
        }
    }

    /// Stops a child that is **still queued**: it never ran, so it spends nothing and its result
    /// is a cancellation with a `not started` summary — never a failure of work it did not do.
    /// Returns `false` when the child was not queued (a running child needs the full stop).
    fn cancel_queued(&self, task_id: &str, reason: &str) -> bool {
        let queued = {
            let mut parents = self.parents.lock().expect("task state");
            let Some(state) = parents
                .values_mut()
                .find(|state| state.children.contains_key(task_id))
            else {
                return false;
            };
            let Some(slot) = state.children.get_mut(task_id) else {
                return false;
            };
            if slot.state.phase != ChildPhase::Queued {
                return false;
            }
            slot.cancel
                .cancel(reason, &pet_kernel::time::now_rfc3339_millis());
            state.queue.retain(|id| id != task_id);
            slot.queued = None;
            true
        };
        if queued {
            self.settle_without_running(
                &task_id.to_string(),
                ChildRunOutcome::cancelled(
                    "this child had not started yet (it was queued for a slot): nothing ran and \
                     no request was spent",
                ),
            );
        }
        queued
    }

    /// Empties the queue of a turn that is finishing, **except** the children in `keep`.
    ///
    /// A kept child is one the turn's normal end deliberately leaves running (a detached child
    /// the user's school authorized). It stays in the queue, in its original position, so the
    /// next free slot admits it — `admit_next` is what starts it, never this drain. Every other
    /// queued child is settled as a cancellation with a `not-started` summary, in order.
    fn drain_queue(&self, parent_turn_id: &str, reason: &str, keep: &[TaskId]) {
        // Collected under the lock, settled outside it: `cancel_queued` writes the durable
        // record, and no store write may run holding the parent-state lock.
        let draining: Vec<TaskId> = {
            let parents = self.parents.lock().expect("task state");
            let Some(state) = parents.get(parent_turn_id) else {
                return;
            };
            state
                .queue
                .iter()
                .filter(|task_id| !keep.iter().any(|kept| kept == *task_id))
                .cloned()
                .collect()
        };
        for task_id in draining {
            if !self.cancel_queued(&task_id, reason) {
                continue;
            }
        }
    }

    /// The queued children of this turn that were spawned `detached`.
    ///
    /// These are the ones a normal end must not cancel: the user's school authorized them, and
    /// a slot is all they are waiting for (F3B C1; see [`TaskService::finish_after_terminal`]).
    fn queued_detached(&self, parent_turn_id: &str) -> Vec<TaskId> {
        let parents = self.parents.lock().expect("task state");
        let Some(state) = parents.get(parent_turn_id) else {
            return Vec::new();
        };
        state
            .queue
            .iter()
            .filter(|task_id| {
                state.children.get(*task_id).is_some_and(|slot| {
                    slot.detached && slot.state.phase == ChildPhase::Queued && slot.queued.is_some()
                })
            })
            .cloned()
            .collect()
    }

    /// Whether this turn still admits work (a stop closes it; a normal end does not).
    fn dispatch_is_open(&self, parent_turn_id: &str) -> bool {
        self.parents
            .lock()
            .expect("task state")
            .get(parent_turn_id)
            .is_some_and(|state| state.dispatch_open)
    }

    fn narrow_paths(
        &self,
        parent: &ParentScope,
        requested: &[String],
    ) -> Result<Vec<String>, TaskError> {
        if requested.is_empty() || parent.parent_scope_roots.is_empty() {
            return Ok(requested.to_vec());
        }
        for path in requested {
            let inside = parent.parent_scope_roots.iter().any(|root| {
                let root = root.trim_end_matches(['/', '\\']);
                let candidate = path.trim_end_matches(['/', '\\']);
                candidate == root
                    || candidate.starts_with(&format!("{root}/"))
                    || candidate.starts_with(&format!("{root}\\"))
                    || Path::new(root).starts_with(candidate)
            });
            if !inside {
                return Err(TaskError::PathOutsideParentScope {
                    path: path.clone(),
                    allowed: parent.parent_scope_roots.clone(),
                });
            }
        }
        Ok(requested.to_vec())
    }

    /// Records a child's outcome exactly once, in one order: **write it down, then publish it**.
    ///
    /// The kind is decided from the cancel token's **reason**, not from "was it cancelled":
    /// a limit that ran out (`task deadline` / `task tool time limit`) is a `failed` result the
    /// parent has to re-plan around, while any other cancellation is the user's own stop. The
    /// first requester owns the reason (`pet_kernel::CancelToken::cancel`), so a parent stop
    /// that landed before the deadline keeps its own meaning.
    ///
    /// Nothing is published before the row is: the terminal phase, the result the parent may
    /// read, the history line, the budget refund and the liveness release all say "this child is
    /// over", and each of them would be a claim the store contradicts once the write is refused.
    /// A refused write therefore leaves the child exactly as it was — non-terminal, still live,
    /// its reservation still held — with the record it wanted to make kept for the retry.
    fn settle(
        &self,
        task_id: &TaskId,
        outcome: ChildRunOutcome,
        cancel: &CancelToken,
        limits: &ChildLimits,
        forced: Option<(ResultKind, String)>,
        base_digest: &str,
    ) {
        self.settle_with_deadline_usage(
            task_id,
            outcome,
            cancel,
            limits,
            forced,
            base_digest,
            None,
        );
    }

    #[allow(clippy::too_many_arguments)]
    fn settle_with_deadline_usage(
        &self,
        task_id: &TaskId,
        outcome: ChildRunOutcome,
        cancel: &CancelToken,
        limits: &ChildLimits,
        forced: Option<(ResultKind, String)>,
        base_digest: &str,
        deadline_usage: Option<ChildDeadlineUsage>,
    ) {
        let Some((parent_turn_id, pool, mut pending)) =
            self.decide_settlement(task_id, outcome, cancel, limits, forced, base_digest)
        else {
            return;
        };
        if let Some(usage) = deadline_usage {
            debug_assert!(pending.deadline_usage.is_none());
            pending.deadline_usage = Some(usage);
        }
        let durable = self.write_settlement(task_id, &pending);
        self.publish_settlement(task_id, &parent_turn_id, &pool, pending, durable);
    }

    /// Decides what the settlement says and marks the slot as being written, publishing nothing.
    ///
    /// A settlement that was already decided and then refused is **that** settlement, retried: a
    /// stop that arrives afterwards must not rewrite a committed run as cancelled, and a retry
    /// must not refund a second time or add a second history line. `None` = there is nothing to
    /// do: the child is already settled, another thread is writing it, or the slot is gone.
    fn decide_settlement(
        &self,
        task_id: &TaskId,
        outcome: ChildRunOutcome,
        cancel: &CancelToken,
        limits: &ChildLimits,
        forced: Option<(ResultKind, String)>,
        base_digest: &str,
    ) -> Option<(String, Arc<Mutex<BudgetPool>>, Box<PendingSettlement>)> {
        let limit_reason = limit_reason(cancel);
        let (kind, summary) = match forced {
            // A settlement the service itself decided (a child that outlived its own
            // cancellation): the reason is already in the summary, and there is no outcome to
            // reconcile because the runner never produced one.
            Some((kind, summary)) => (kind, summary),
            None => {
                let kind = if limit_reason.is_some() {
                    // A time limit that ran out is a failure the parent must re-plan around,
                    // never a success and never a plain cancel: the child was stopped by its
                    // bound.
                    ResultKind::Failed
                } else if cancel.is_cancelled() {
                    ResultKind::Cancelled
                } else {
                    outcome.kind
                };
                // The runner that honoured the tool clock words this itself (see `runner.rs`);
                // this line only makes sure a failure caused by the clock is never left unnamed.
                let summary = if kind == ResultKind::Failed
                    && limits.tool.tripped()
                    && outcome.summary.trim().is_empty()
                {
                    limits.tool.limit_report()
                } else {
                    outcome.summary.clone()
                };
                (kind, summary)
            }
        };
        // The pool belongs to the parent turn, so it is read from there rather than passed in:
        // the same lock order the cancellation path uses (parents, then pool).
        let mut parents = self.parents.lock().expect("task state");
        let (parent_turn_id, state) = parents
            .iter_mut()
            .find(|(_, state)| state.children.contains_key(task_id))
            .map(|(id, state)| (id.clone(), state))?;
        let pool = Arc::clone(&state.pool);
        let requests_used = pool.lock().expect("budget pool").spent_by(task_id);
        let slot = state.children.get_mut(task_id)?;
        if slot.state.phase.is_terminal() || slot.settle_in_flight {
            // Second settlement, or one already being written: nothing else happens here.
            return None;
        }
        slot.settle_in_flight = true;
        let pending = match slot.pending_settle.take() {
            Some(pending) => pending,
            None => {
                let child_session_id = slot.state.child_session_id.clone();
                // This run's revision **is** its generation: the first run writes revision 1, the
                // first resume revision 2, and so on. A fixed `1` made every resumed run collide
                // with the first one's key, and the dedupe insert then dropped the new outcome
                // without a word.
                let run_generation = slot.run_generation;
                let revision = run_generation.max(pet_store::tasks::FIRST_RUN_GENERATION);
                let result = TaskResult {
                    task_id: task_id.clone(),
                    parent_turn_id: parent_turn_id.clone(),
                    child_session_id: child_session_id.clone(),
                    result_revision: revision,
                    kind,
                    summary: summary.clone(),
                    result_ref: format!("task-result://{task_id}/{revision}"),
                    artifact_refs: outcome.artifact_refs.clone(),
                    verification_state: outcome.verification_state,
                    base_digest: base_digest.to_string(),
                    changed_paths: outcome.changed_paths.clone(),
                    requests_used,
                };
                let phase = if kind == ResultKind::Unknown {
                    ChildPhase::Unknown
                } else {
                    ChildPhase::Settled
                };
                // A child stopped from outside gets one line saying so, written here — in the
                // settlement, before the result it caused — and never at the moment the stop was
                // asked for: a stop that is asked for and then refused would otherwise leave a
                // line claiming something that did not happen. `started` is the pool's own answer
                // to "did this child ever get a request out", so it is a fact rather than a guess
                // from the clock. A child stopped by its own bound (deadline, tool time) is not
                // this: its result already names the dimension that ran out, and calling that a
                // cancel would blur "the user stopped it" into "it ran out of time".
                let mut events = Vec::new();
                let stopped_from_outside = cancel.is_cancelled() && limit_reason.is_none();
                if stopped_from_outside {
                    events.push(TaskEvent::new(
                        TaskEventKind::Cancelled,
                        task_id.clone(),
                        parent_turn_id.clone(),
                        child_session_id.clone(),
                        revision,
                        0,
                        Some(
                            if requests_used > 0 {
                                "started"
                            } else {
                                "not_started"
                            }
                            .to_string(),
                        ),
                    ));
                }
                events.push(TaskEvent::new(
                    TaskEventKind::Result,
                    task_id.clone(),
                    parent_turn_id.clone(),
                    child_session_id,
                    revision,
                    requests_used,
                    Some(match limit_reason {
                        // Named on the durable line too: "failed" alone does not say which bound
                        // it was.
                        Some(reason) => format!("{}: {}", kind.as_str(), reason),
                        None => kind.as_str().to_string(),
                    }),
                ));
                let now = pet_kernel::time::now_rfc3339_millis();
                Box::new(PendingSettlement {
                    deadline_usage: None,
                    generation: run_generation,
                    // `unknown` is not a settlement of the run: it is the record of a run nobody
                    // can vouch for, and the state has to say so.
                    wanted: if kind == ResultKind::Unknown {
                        "unknown"
                    } else {
                        "settled"
                    },
                    phase,
                    result: result.clone(),
                    events,
                    row: TaskResultRow {
                        task_id: task_id.clone(),
                        parent_turn_id: parent_turn_id.clone(),
                        result_revision: revision,
                        kind: kind.as_str().to_string(),
                        summary: result.summary.clone(),
                        result_ref: result.result_ref.clone(),
                        artifact_refs: serde_json::to_string(&result.artifact_refs)
                            .unwrap_or_default(),
                        verification_state: result.verification_state.as_str().to_string(),
                        base_digest: result.base_digest.clone(),
                        changed_paths: serde_json::to_string(&result.changed_paths)
                            .unwrap_or_default(),
                        requests_used,
                        recorded_at: now,
                        consumed_at: None,
                        merge_committed_at: None,
                        merge_claim_at: None,
                    },
                    failure: None,
                })
            }
        };
        Some((parent_turn_id, pool, pending))
    }

    /// Takes back a settlement that was decided earlier and refused, marking it as being written.
    ///
    /// This is the retry: it writes the **same** record, so what a parent reads afterwards is
    /// what the child actually did. `None` = nothing is pending, or another thread owns the
    /// attempt (and will publish or keep it).
    fn claim_pending_settlement(
        &self,
        task_id: &TaskId,
    ) -> Option<(String, Arc<Mutex<BudgetPool>>, Box<PendingSettlement>)> {
        let mut parents = self.parents.lock().expect("task state");
        let (parent_turn_id, state) = parents
            .iter_mut()
            .find(|(_, state)| state.children.contains_key(task_id))
            .map(|(id, state)| (id.clone(), state))?;
        let pool = Arc::clone(&state.pool);
        let slot = state.children.get_mut(task_id)?;
        if slot.settle_in_flight || slot.state.phase.is_terminal() {
            return None;
        }
        let pending = slot.pending_settle.take()?;
        slot.settle_in_flight = true;
        Some((parent_turn_id, pool, pending))
    }

    /// Makes one settlement durable. `Ok(())` = the row and its result are in the store (or there
    /// is no store, in which case memory is the only record there is); `Err` = the store refused,
    /// and the caller must publish nothing.
    ///
    /// One transaction, guarded by the run generation: a late settlement of run N cannot close run
    /// N+1, and a settlement whose state or generation moved is a `Conflict` that wrote nothing at
    /// all. Both answers are reported, not swallowed — the operator is the only one who can act on
    /// a child whose record cannot be written.
    fn write_settlement(
        &self,
        task_id: &TaskId,
        pending: &PendingSettlement,
    ) -> Result<(), String> {
        let Some(store) = &self.store else {
            return Ok(());
        };
        if let Some((identity, usage)) = &pending.deadline_usage {
            for attempt in 1..=3 {
                match pet_loop::recovery::settle_child_deadline(store, identity, usage) {
                    Ok(()) => break,
                    Err(pet_loop::LoopError::Store(error))
                        if error.is_lock_conflict() && attempt < 3 =>
                    {
                        std::thread::sleep(Duration::from_millis(10 * attempt));
                    }
                    Err(error) => return Err(format!("child turn deadline settlement: {error}")),
                }
            }
        }
        let now = pet_kernel::time::now_rfc3339_millis();
        match store.task_settle_run(
            task_id,
            pending.generation,
            pending.wanted,
            pending.row.clone(),
            &now,
        ) {
            Ok(pet_store::tasks::SettleOutcome::Written) => Ok(()),
            Ok(pet_store::tasks::SettleOutcome::Conflict) => Err(format!(
                "run {} was not written: the row is not that run any more (its state or \
                 generation moved), so it belongs to another settlement",
                pending.generation
            )),
            Err(error) => Err(format!(
                "run {} could not be written: {error}",
                pending.generation
            )),
        }
    }

    /// Publishes a settlement that is now durable — or keeps it for the next attempt.
    ///
    /// Publishing is the whole tail of a settlement: the terminal phase, the result the parent may
    /// read, the history lines, and then the three facts that say the child is over (its
    /// reservation goes back, its liveness claim is given up, a finished turn may be reclaimed).
    /// Every one of them is a claim the row has to back, which is why none of them happens before
    /// [`TaskService::write_settlement`] says the row is there.
    ///
    /// `true` = the record is published (the slot is terminal); `false` = it was kept for a retry
    /// or there was nothing left to publish.
    fn publish_settlement(
        &self,
        task_id: &TaskId,
        parent_turn_id: &str,
        pool: &Arc<Mutex<BudgetPool>>,
        mut pending: Box<PendingSettlement>,
        durable: Result<(), String>,
    ) -> bool {
        let mut parents = self.parents.lock().expect("task state");
        let Some(state) = parents.get_mut(parent_turn_id) else {
            return false;
        };
        if !state.children.contains_key(task_id) {
            return false;
        }
        let events = {
            let slot = state
                .children
                .get_mut(task_id)
                .expect("the child was just found");
            slot.settle_in_flight = false;
            if let Err(text) = durable {
                // Nothing is published. The child stays non-terminal, its liveness claim stands
                // and its reservation is untouched — all three are still true, because the store
                // says this run is still open.
                eprintln!("pet-harness: task {task_id} is still not settled: {text}");
                pending.failure = Some(text);
                slot.pending_settle = Some(pending);
                return false;
            }
            slot.state.phase = pending.phase;
            slot.state.result = Some(pending.result.clone());
            slot.pending_settle = None;
            std::mem::take(&mut pending.events)
        };
        state.events.extend(events);
        drop(parents);
        pool.lock().expect("budget pool").refund(task_id);
        if let Some(store) = &self.store {
            store.task_live_release(task_id);
        }
        // Last child settled, or there was none to wait for: a parent turn that already
        // ended has nothing left to bound.
        self.drop_finished_turn(parent_turn_id);
        true
    }

    /// Retries every settlement this turn decided but could not write down.
    ///
    /// Only the write is retried, never the decision: what the child did is already on the slot,
    /// and a turn that ends now has no business reopening it. Called where a turn is about to
    /// count what is still live — a slot holding an unwritten record would otherwise keep the
    /// turn from ever being reclaimed — and it is the **explicit** way back for a record a cancel
    /// could not write: the reservation and the liveness claim stay held until it lands, so a
    /// parent cancel is not the end of a child whose story never reached the store.
    ///
    /// `usize` = how many of them are now published.
    pub fn retry_pending_settlements(&self, parent_turn_id: &str) -> usize {
        let ids: Vec<TaskId> = {
            let parents = self.parents.lock().expect("task state");
            parents
                .get(parent_turn_id)
                .map(|state| {
                    state
                        .children
                        .iter()
                        .filter(|(_, slot)| slot.pending_settle.is_some() && !slot.settle_in_flight)
                        .map(|(task_id, _)| task_id.clone())
                        .collect()
                })
                .unwrap_or_default()
        };
        let mut published = 0;
        for task_id in ids {
            let Some((turn, pool, pending)) = self.claim_pending_settlement(&task_id) else {
                continue;
            };
            let durable = self.write_settlement(&task_id, &pending);
            if self.publish_settlement(&task_id, &turn, &pool, pending, durable) {
                published += 1;
            }
        }
        published
    }

    pub async fn prepare_merge(
        &self,
        identity: &pet_kernel::Identity,
    ) -> Result<Option<pet_tools::task_merge::MergeProposal>, String> {
        let turn = pet_tools::task_merge::parent_turn(identity)?;
        let deadline = tokio::time::Instant::now() + Duration::from_secs(20);
        while self
            .list(turn)
            .iter()
            .any(|child| !child.phase.is_terminal())
            && tokio::time::Instant::now() < deadline
        {
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        let mut parents = self.parents.lock().map_err(|_| "task state unavailable")?;
        let Some(state) = parents.get_mut(turn) else {
            return Ok(None);
        };
        if state
            .children
            .values()
            .any(|slot| !slot.state.phase.is_terminal())
        {
            return Err("child tasks have not settled; no merge was prepared".into());
        }
        let inputs: Vec<_> = state
            .children
            .values()
            .filter(|slot| !slot.consumed && slot.state.workspace_mode.may_write())
            .filter_map(|slot| slot.state.result.clone())
            .filter(|result| matches!(result.kind, ResultKind::Committed | ResultKind::Conflict))
            .collect();
        if inputs.is_empty() {
            return Ok(None);
        }
        let mut before = BTreeMap::new();
        let mut parent_changes = BTreeMap::new();
        let mut bytes = BTreeMap::new();
        let mut sources = BTreeMap::new();
        for input in &inputs {
            for change in &input.changed_paths {
                let live = merge_path(&state.workspace_root, &change.path)?;
                let current = merge_sha(&live)?;
                before.insert(change.path.clone(), current.clone());
                if current != change.before_sha {
                    parent_changes.insert(
                        change.path.clone(),
                        ChangedPath {
                            path: change.path.clone(),
                            before_sha: change.before_sha.clone(),
                            after_sha: current,
                            kind: crate::tasks::model::ChangeKind::Modified,
                        },
                    );
                }
                if let Some(expected) = &change.after_sha {
                    let source =
                        merge_path(&child_workspace(&self.root, &input.task_id), &change.path)?;
                    let content = std::fs::read(&source).map_err(|error| {
                        format!("child source {} unreadable: {error}", change.path)
                    })?;
                    if pet_kernel::canonical::sha256_digest(&content) != *expected {
                        return Err(format!(
                            "child source {} differs from result revision {}",
                            change.path, input.result_revision
                        ));
                    }
                    sources.insert(
                        format!("{}:{}", input.task_id, change.path),
                        (source, expected.clone()),
                    );
                    bytes.entry(change.path.clone()).or_insert(content);
                }
            }
        }
        let children = inputs
            .iter()
            .map(|result| crate::tasks::merge::ChildMergeInput {
                task_id: result.task_id.clone(),
                result_ref: result.result_ref.clone(),
                base_digest: result.base_digest.clone(),
                changed: result.changed_paths.clone(),
                kind: result.kind,
                verification_state: result.verification_state,
            })
            .collect::<Vec<_>>();
        let parent_changes: Vec<_> = parent_changes.into_values().collect();
        let plan = crate::tasks::merge::plan_merge(
            &children,
            &crate::tasks::merge::ParentChanges {
                base_digest: inputs[0].base_digest.clone(),
                changed: parent_changes.clone(),
            },
        );
        // F3B C3: the digest is a pure function of the inputs, so the same proposal can be
        // rebuilt from the durable rows after this turn's state is reclaimed (or after a
        // restart) and still answer to the same digest.
        let digest = crate::tasks::merge::plan_digest(identity, &inputs, &parent_changes)?;
        let frozen = FrozenMerge {
            owner: identity.clone(),
            digest,
            plan,
            inputs,
            before,
            bytes,
            sources,
        };
        let proposal = merge_proposal_of(&frozen, &state.workspace_root);
        state.merge = Some(frozen);
        Ok(Some(proposal))
    }

    /// The workspace children work in: the runner knows it, so a rebuilt proposal can find the
    /// parent's tree without a second copy of that fact in the store.
    fn workspace_root(&self) -> Option<PathBuf> {
        self.runner.workspace_root()
    }

    /// The frozen proposal if this process still holds it, otherwise one **rebuilt** from the
    /// durable result rows and the current workspace (F3B C3, §14.4).
    ///
    /// `None` = there is no proposal to talk about (the turn never prepared one and nothing on
    /// disk says it should exist). `Err` = it should exist but cannot be rebuilt, and that is
    /// said out loud rather than answered with an empty proposal.
    fn frozen_or_rebuilt(
        &self,
        identity: &pet_kernel::Identity,
    ) -> Result<Option<(FrozenMerge, PathBuf, bool)>, String> {
        let turn = pet_tools::task_merge::parent_turn(identity)?;
        {
            let parents = self.parents.lock().map_err(|_| "task state unavailable")?;
            if let Some(state) = parents.get(turn) {
                if let Some(plan) = state.merge.clone() {
                    let root = state.workspace_root.clone();
                    return Ok(Some((plan, root, false)));
                }
            }
        }
        let root = self.workspace_root().ok_or(
            "this process cannot state the workspace, so the merge proposal cannot be rebuilt",
        )?;
        Ok(self
            .rebuild_merge(identity, &root)?
            .map(|plan| (plan, root, true)))
    }

    /// Recomputes a proposal from what is **durable**: the child result rows of this turn and the
    /// files on disk. Same inputs, same digest — so a parent whose in-memory state was reclaimed
    /// (or a process that restarted) can still commit the plan the model was shown.
    fn rebuild_merge(
        &self,
        identity: &pet_kernel::Identity,
        workspace_root: &Path,
    ) -> Result<Option<FrozenMerge>, String> {
        let Some(store) = self.store.as_ref() else {
            return Ok(None);
        };
        let turn = pet_tools::task_merge::parent_turn(identity)?;
        let rows = store
            .task_children(turn)
            .map_err(|error| format!("the child rows could not be read: {error}"))?;
        let results = store
            .task_results(turn)
            .map_err(|error| format!("the result rows could not be read: {error}"))?;
        let mut inputs: Vec<TaskResult> = Vec::new();
        for row in &rows {
            // Only a child that could write has anything to merge, and only its current result
            // counts: a consumed one is already in the parent's tree.
            if !WorkspaceMode::parse(&row.workspace_mode).is_some_and(|mode| mode.may_write()) {
                continue;
            }
            // A result is still mergeable when nobody has claimed it **or** when it was
            // claimed but no merge was ever recorded — the residue of a commit that rolled back
            // and could not give the claim back. The old rule (`consumed_at IS NULL`) would have
            // treated that residue as "already merged", which is the other half of the same lie.
            let Some(result) = results.iter().find(|result| {
                result.task_id == row.task_id
                        && result.merge_committed_at.is_none()
                        // A claim this build did **not** make (`consumed_at` set, no
                        // `merge_claim_at`) is a row from an older build: it may already be
                        // in the parent's tree, and rebuilding it would merge the same work
                        // twice. Left out of the rebuild, not guessed at.
                        && (result.consumed_at.is_none() || result.merge_claim_at.is_some())
            }) else {
                continue;
            };
            let kind = match result.kind.as_str() {
                "committed" => ResultKind::Committed,
                "conflict" => ResultKind::Conflict,
                // The other terminal kinds contribute no claims (same rule as `plan_merge`).
                _ => continue,
            };
            inputs.push(TaskResult {
                task_id: row.task_id.clone(),
                parent_turn_id: row.parent_turn_id.clone(),
                child_session_id: row.child_session_id.clone(),
                result_revision: result.result_revision,
                kind,
                summary: result.summary.clone(),
                result_ref: result.result_ref.clone(),
                artifact_refs: serde_json::from_str(&result.artifact_refs).unwrap_or_default(),
                verification_state: VerificationState::parse(&result.verification_state)
                    .unwrap_or(VerificationState::Unverified),
                base_digest: result.base_digest.clone(),
                changed_paths: serde_json::from_str(&result.changed_paths).unwrap_or_default(),
                requests_used: result.requests_used,
            });
        }
        if inputs.is_empty() {
            return Ok(None);
        }
        inputs.sort_by(|left, right| left.task_id.cmp(&right.task_id));
        let mut before = BTreeMap::new();
        let mut parent_changes = BTreeMap::new();
        let mut bytes = BTreeMap::new();
        let mut sources = BTreeMap::new();
        for input in &inputs {
            for change in &input.changed_paths {
                let live = merge_path(workspace_root, &change.path)?;
                let current = merge_sha(&live)?;
                before.insert(change.path.clone(), current.clone());
                if current != change.before_sha {
                    parent_changes.insert(
                        change.path.clone(),
                        ChangedPath {
                            path: change.path.clone(),
                            before_sha: change.before_sha.clone(),
                            after_sha: current,
                            kind: crate::tasks::model::ChangeKind::Modified,
                        },
                    );
                }
                if let Some(expected) = &change.after_sha {
                    let source =
                        merge_path(&child_workspace(&self.root, &input.task_id), &change.path)?;
                    let content = std::fs::read(&source).map_err(|error| {
                        format!("child source {} unreadable: {error}", change.path)
                    })?;
                    if pet_kernel::canonical::sha256_digest(&content) != *expected {
                        return Err(format!(
                            "child source {} no longer matches result revision {}",
                            change.path, input.result_revision
                        ));
                    }
                    sources.insert(
                        format!("{}:{}", input.task_id, change.path),
                        (source, expected.clone()),
                    );
                    bytes.entry(change.path.clone()).or_insert(content);
                }
            }
        }
        let children = merge_children(&inputs);
        let parent_changes: Vec<_> = parent_changes.into_values().collect();
        let plan = crate::tasks::merge::plan_merge(
            &children,
            &crate::tasks::merge::ParentChanges {
                base_digest: inputs[0].base_digest.clone(),
                changed: parent_changes.clone(),
            },
        );
        let digest = crate::tasks::merge::plan_digest(identity, &inputs, &parent_changes)?;
        Ok(Some(FrozenMerge {
            owner: identity.clone(),
            digest,
            plan,
            inputs,
            before,
            bytes,
            sources,
        }))
    }

    pub fn merge_proposal(
        &self,
        identity: &pet_kernel::Identity,
        digest: &str,
    ) -> Result<pet_tools::task_merge::MergeProposal, String> {
        let (plan, root, rebuilt) = self
            .frozen_or_rebuilt(identity)?
            .ok_or("no frozen merge plan")?;
        check_owner_any(&plan, identity, digest, rebuilt)?;
        Ok(merge_proposal_of(&plan, &root))
    }

    pub fn recheck_merge(
        &self,
        identity: &pet_kernel::Identity,
        digest: &str,
    ) -> Result<(), String> {
        let (plan, _root, rebuilt) = self
            .frozen_or_rebuilt(identity)?
            .ok_or("no frozen merge plan")?;
        check_owner_any(&plan, identity, digest, rebuilt)?;
        let parents = self.parents.lock().map_err(|_| "task state unavailable")?;
        match parents.get(pet_tools::task_merge::parent_turn(identity)?) {
            // The frozen plan is judged against the tree it was prepared on, exactly as before.
            Some(state) if state.merge.is_some() => recheck_frozen(state, &plan),
            // A rebuilt plan is judged by its **inputs**: the child's own base has to still be
            // what the parent's tree says, and no result may have been consumed. Anything else
            // means the parent moved after the child started — re-review, do not merge.
            _ => recheck_rebuilt(&plan),
        }
    }

    pub fn commit_merge(
        &self,
        identity: &pet_kernel::Identity,
        digest: &str,
    ) -> pet_kernel::ports::ToolExecution {
        // F3B C3: a plan this process no longer holds is rebuilt from the durable rows and
        // committed by the same rules — the frozen path below is untouched for the common case.
        let frozen_here = pet_tools::task_merge::parent_turn(identity)
            .ok()
            .and_then(|turn| {
                self.parents
                    .lock()
                    .ok()
                    .and_then(|parents| parents.get(turn).and_then(|state| state.merge.clone()))
            })
            .is_some();
        if !frozen_here {
            return self.commit_merge_rebuilt(identity, digest);
        }
        use pet_kernel::ports::ToolExecution;
        let mut started = false;
        let mut rewind_commits = Vec::<pet_kernel::ports::RewindCommit>::new();
        // What this commit has changed so far. A merge writes file by file, so a failure on
        // file two leaves file one rewritten in the user's tree unless somebody kept its
        // pre-image — this is that somebody.
        let mut applied: Vec<MergeWrite> = Vec::new();
        // The claims this commit has taken on the children's results. Consumption is
        // one-way in the store, so a claim taken and then abandoned strands the work: the
        // parent's next attempt is refused as "already consumed" while the tree is untouched.
        let mut claims: Vec<(TaskId, u64)> = Vec::new();
        let outcome = (|| -> Result<ToolExecution, String> {
            let mut parents = self.parents.lock().map_err(|_| "task state unavailable")?;
            let turn = pet_tools::task_merge::parent_turn(identity)?;
            let state = parents.get_mut(turn).ok_or("parent has no merge")?;
            let plan = state.merge.as_ref().ok_or("no frozen merge plan")?.clone();
            check_merge_owner(&plan, identity, digest)?;
            recheck_frozen(state, &plan)?;
            if !plan.plan.conflicts().is_empty() {
                return Ok(ToolExecution::not_started(
                    pet_kernel::ErrorClass::InvalidInput,
                    "merge conflict: parent bytes kept; model or user must resolve candidates",
                )
                .with_details(
                    serde_json::json!({"planDigest":digest,"conflicts":plan.plan.conflicts()}),
                ));
            }
            let mut written = Vec::new();
            let mut deleted = Vec::new();
            for change in &plan.plan.outcomes {
                if let crate::tasks::merge::MergeOutcome::Applied { path, change, .. } = change {
                    let destination = merge_path(&state.workspace_root, path)?;
                    // One read does both jobs: it proves the parent has not moved since the
                    // plan was frozen, and it is the pre-image a later failure has to put back.
                    let before_bytes = match std::fs::read(&destination) {
                        Ok(bytes) => Some(bytes),
                        Err(error) if error.kind() == std::io::ErrorKind::NotFound => None,
                        Err(error) => {
                            return Err(format!("{path}: merge pre-image unreadable: {error}"));
                        }
                    };
                    let before_digest = before_bytes
                        .as_deref()
                        .map(pet_kernel::canonical::sha256_digest);
                    if before_digest != plan.before[path] {
                        return Err(format!("{path}: parent changed at commit"));
                    }
                    started = true;
                    match change {
                        crate::tasks::model::ChangeKind::Deleted => {
                            std::fs::remove_file(&destination)
                                .map_err(|error| error.to_string())?;
                            rewind_commits.push(pet_kernel::ports::RewindCommit {
                                path: pet_kernel::paths::display_path(&destination),
                                digest: None,
                            });
                            // §2 L2: this file's settlement is durable **now**, not when the
                            // tool returns. A batch that dies on its next file still has to
                            // be undoable for this one, and until `settle` runs the
                            // credential exists only in this process's memory.
                            if let Some(store) = self.store.as_ref() {
                                let _ = crate::rewind_service::record_after_path(
                                    store,
                                    identity,
                                    turn,
                                    &pet_kernel::paths::display_path(&destination),
                                    None,
                                );
                            }
                            applied.push(MergeWrite {
                                path: path.clone(),
                                destination: destination.clone(),
                                before_bytes,
                                before_digest,
                            });
                            deleted.push(path.clone());
                        }
                        _ => {
                            if let Some(parent) = destination.parent() {
                                std::fs::create_dir_all(parent)
                                    .map_err(|error| error.to_string())?;
                            }
                            // L2 §2: the merge writes through the same publish primitive as
                            // every other write tool. `std::fs::write` here meant one file in
                            // a multi-file merge could be left half-written, and the batch
                            // promises per-file atomicity rather than a batch transaction —
                            // so half of a file was never a legitimate outcome.
                            pet_tools::write_atomically(&destination, &plan.bytes[path])
                                .map_err(|error| error.to_string())?;
                            let after =
                                Some(pet_kernel::canonical::sha256_digest(&plan.bytes[path]));
                            rewind_commits.push(pet_kernel::ports::RewindCommit {
                                path: pet_kernel::paths::display_path(&destination),
                                digest: after.clone(),
                            });
                            // §2 L2: same reason as the delete branch — the credential for
                            // the file just published is on disk before the next one is
                            // touched, so "the first two can still be undone" is a fact and
                            // not an intention.
                            if let Some(store) = self.store.as_ref() {
                                let _ = crate::rewind_service::record_after_path(
                                    store,
                                    identity,
                                    turn,
                                    &pet_kernel::paths::display_path(&destination),
                                    after,
                                );
                            }
                            applied.push(MergeWrite {
                                path: path.clone(),
                                destination: destination.clone(),
                                before_bytes,
                                before_digest,
                            });
                            written.push(path.clone());
                        }
                    }
                }
            }
            // The claims are taken **after** the files are in place (a claim on work that was
            // never written is the worse half of the two), and the in-memory half is only
            // mirrored once every claim is taken, so memory never says "consumed" about a
            // result the store does not.
            for input in &plan.inputs {
                let slot = state
                    .children
                    .get(&input.task_id)
                    .ok_or_else(|| format!("child result vanished: {}", input.task_id))?;
                if slot.consumed {
                    return Err(format!(
                        "{}: this result is already folded into the parent",
                        input.task_id
                    ));
                }
            }
            let claimed_at = pet_kernel::time::now_rfc3339_millis();
            // One **group** transaction for the whole batch (F3B C3): claiming result by result
            // left a half-claimed batch behind when the second one refused, and no failure path
            // could tell that apart from a deliberate claim.
            if let Some(store) = &self.store {
                store
                    .claim_merge_results(&merge_entries(&plan.inputs), &claimed_at)
                    .map_err(|error| format!("the merge claims could not be taken: {error}"))?;
                claims.extend(
                    plan.inputs
                        .iter()
                        .map(|input| (input.task_id.clone(), input.result_revision)),
                );
            }
            // F3B C3: the durable **success** credential for the whole batch, in one
            // transaction, written after every file is in place and the batch is claimed — and
            // before anything is reported as merged. A refusal here takes the batch back (the
            // error below rolls the files back and releases the claims), so a partial success
            // cannot exist.
            if let Some(store) = &self.store {
                store
                    .commit_merge_results(&merge_entries(&plan.inputs), &claimed_at)
                    .map_err(|error| format!("the merge could not be recorded: {error}"))?;
            }
            for input in &plan.inputs {
                if let Some(slot) = state.children.get_mut(&input.task_id) {
                    slot.consumed = true;
                }
            }
            state.merge = None;
            // The commit happened: one line per child it consumed, written here rather than
            // when the plan was prepared, because preparing writes nothing and a refusal
            // must leave the history untouched. The plan is cleared above, so a second commit
            // of the same plan cannot produce a second line.
            let applied: Vec<String> = written
                .iter()
                .chain(deleted.iter())
                .map(|path| path.to_string())
                .collect();
            let note = format!(
                "merged into the parent tree: {} file(s) [{}]",
                applied.len(),
                applied.join(", ")
            );
            for input in &plan.inputs {
                state.events.push(TaskEvent::new(
                    TaskEventKind::Merged,
                    input.task_id.clone(),
                    input.parent_turn_id.clone(),
                    input.child_session_id.clone(),
                    input.result_revision,
                    0,
                    Some(note.clone()),
                ));
            }
            let mut execution = ToolExecution::succeeded(
                "frozen child artifacts merged; parent verification required",
                Vec::new(),
            );
            execution.side_effect_started = !written.is_empty() || !deleted.is_empty();
            execution.details = Some(
                serde_json::json!({"planDigest":digest,"written":written,"deleted":deleted,"conflicts":[]}),
            );
            Ok(execution)
        })();
        let mut execution = match outcome {
            Ok(execution) => execution,
            Err(error) => {
                // The commit died part way through. What it had already changed is put back
                // before the caller is told anything, because the alternative is a tree that
                // disagrees with a record that says "failed": half a merge in the user's
                // files and no line anywhere saying so. The rollback is verified by digest,
                // so its answer is evidence rather than an intention.
                let rollback = roll_back_merge(&applied);
                let (claims_released, claims_failed) = self.release_claims(&claims);
                let (outcome_kind, side_effect_started, error_class, word) = if rollback.complete()
                    && claims_failed.is_empty()
                {
                    // Every file is back at its pre-merge bytes and every claim is given back:
                    // nothing of this commit is left anywhere, and the plan is still frozen, so
                    // a retry is possible.
                    (
                        pet_kernel::Outcome::Failed,
                        false,
                        pet_kernel::ErrorClass::InvalidInput,
                        "the merge failed and was rolled back",
                    )
                } else if rollback.complete() {
                    // The files came back but a claim could not be given back. The tree is fine
                    // and the results are not, which is neither a plain failure nor a success:
                    // "failed" would promise a retry that the store refuses.
                    (
                        pet_kernel::Outcome::OutcomeUnknown,
                        true,
                        pet_kernel::ErrorClass::InternalError,
                        "the merge failed, the files were rolled back, and a result claim could NOT be given back",
                    )
                } else {
                    // Something could not be put back. Reporting a plain failure here would
                    // claim a tree nobody proved, so this is an unknown state with the files
                    // that disagree named in the details.
                    (
                        pet_kernel::Outcome::OutcomeUnknown,
                        true,
                        pet_kernel::ErrorClass::InternalError,
                        "the merge failed and could NOT be fully rolled back",
                    )
                };
                let mut execution = ToolExecution::not_started(
                    error_class,
                    format!(
                        "{word}: {error} ({} file(s) put back, {} could not be)",
                        rollback.restored.len(),
                        rollback.failed.len()
                    ),
                );
                execution.outcome = outcome_kind;
                execution.side_effect_started = side_effect_started;
                execution.details = Some(serde_json::json!({
                    "planDigest": digest,
                    "rollback": rollback.to_json(),
                    "claims": {
                        "released": claims_released,
                        "failed": claims_failed,
                    },
                }));
                // A verified rollback changed nothing, so there is nothing to undo: publishing
                // the merge's own `after` credentials would let a later undo put merge bytes
                // back into a tree that never got them. An incomplete rollback is the opposite
                // — those credentials are part of the evidence.
                if rollback.complete() {
                    rewind_commits.clear();
                }
                execution
            }
        };
        let details = execution
            .details
            .get_or_insert_with(|| serde_json::json!({}));
        details[pet_kernel::ports::REWIND_COMMITS_KEY] =
            serde_json::to_value(rewind_commits).expect("rewind commits");
        execution
    }

    /// Commits a proposal that had to be **rebuilt** (F3B C3): the parent's in-memory state is
    /// gone, so everything is read from the durable rows and the files on disk.
    ///
    /// The rules are F0's, unchanged: conflicts refuse and keep the parent's bytes, every file
    /// is published atomically with its rewind credential written before the next one is
    /// touched, a failure puts back what was already written, and the claims are taken **after**
    /// the files are in place and given back if anything fails. What it cannot do is push the
    /// in-memory `merged` events — there is no parent state to push them to; the durable claim
    /// (`consumed_at`) is what survives, and it is the same fact the in-memory line reported.
    fn commit_merge_rebuilt(
        &self,
        identity: &pet_kernel::Identity,
        digest: &str,
    ) -> pet_kernel::ports::ToolExecution {
        use pet_kernel::ports::ToolExecution;
        let turn = pet_tools::task_merge::parent_turn(identity).unwrap_or_default();
        let mut written = Vec::new();
        let mut deleted = Vec::new();
        let mut applied: Vec<MergeWrite> = Vec::new();
        let mut claims: Vec<(TaskId, u64)> = Vec::new();
        let outcome = (|| -> Result<ToolExecution, String> {
            let root = self.workspace_root().ok_or(
                "this process cannot state the workspace, so the rebuilt merge cannot be committed",
            )?;
            let plan = self
                .rebuild_merge(identity, &root)?
                .ok_or("no frozen merge plan")?;
            check_owner_any(&plan, identity, digest, true)?;
            if !plan.plan.conflicts().is_empty() {
                return Ok(ToolExecution::not_started(
                    pet_kernel::ErrorClass::InvalidInput,
                    "merge conflict: parent bytes kept; model or user must resolve candidates",
                )
                .with_details(
                    serde_json::json!({"planDigest":digest,"conflicts":plan.plan.conflicts()}),
                ));
            }
            for change in &plan.plan.outcomes {
                let crate::tasks::merge::MergeOutcome::Applied { path, change, .. } = change else {
                    continue;
                };
                let destination = merge_path(&root, path)?;
                let before_bytes = match std::fs::read(&destination) {
                    Ok(bytes) => Some(bytes),
                    Err(error) if error.kind() == std::io::ErrorKind::NotFound => None,
                    Err(error) => {
                        return Err(format!("{path}: merge pre-image unreadable: {error}"));
                    }
                };
                let before_digest = before_bytes
                    .as_deref()
                    .map(pet_kernel::canonical::sha256_digest);
                if before_digest != plan.before[path] {
                    return Err(format!("{path}: parent changed at commit"));
                }
                match change {
                    crate::tasks::model::ChangeKind::Deleted => {
                        std::fs::remove_file(&destination).map_err(|error| error.to_string())?;
                        if let Some(store) = self.store.as_ref() {
                            let _ = crate::rewind_service::record_after_path(
                                store,
                                identity,
                                turn,
                                &pet_kernel::paths::display_path(&destination),
                                None,
                            );
                        }
                        applied.push(MergeWrite {
                            path: path.clone(),
                            destination: destination.clone(),
                            before_bytes,
                            before_digest,
                        });
                        deleted.push(path.clone());
                    }
                    _ => {
                        if let Some(parent) = destination.parent() {
                            std::fs::create_dir_all(parent).map_err(|error| error.to_string())?;
                        }
                        pet_tools::write_atomically(&destination, &plan.bytes[path])
                            .map_err(|error| error.to_string())?;
                        let after = Some(pet_kernel::canonical::sha256_digest(&plan.bytes[path]));
                        if let Some(store) = self.store.as_ref() {
                            let _ = crate::rewind_service::record_after_path(
                                store,
                                identity,
                                turn,
                                &pet_kernel::paths::display_path(&destination),
                                after,
                            );
                        }
                        applied.push(MergeWrite {
                            path: path.clone(),
                            destination: destination.clone(),
                            before_bytes,
                            before_digest,
                        });
                        written.push(path.clone());
                    }
                }
            }
            // Claims and the success credential, both as **group** transactions — the same two
            // primitives the in-memory path uses, so the two commits cannot drift apart.
            let claimed_at = pet_kernel::time::now_rfc3339_millis();
            let Some(store) = self.store.as_ref() else {
                return Err("this process has no store, so the claim cannot be recorded".into());
            };
            store
                .claim_merge_results(&merge_entries(&plan.inputs), &claimed_at)
                .map_err(|error| format!("the merge claims could not be taken: {error}"))?;
            claims.extend(
                plan.inputs
                    .iter()
                    .map(|input| (input.task_id.clone(), input.result_revision)),
            );
            store
                .commit_merge_results(&merge_entries(&plan.inputs), &claimed_at)
                .map_err(|error| format!("the merge could not be recorded: {error}"))?;
            let applied_paths: Vec<String> = written
                .iter()
                .chain(deleted.iter())
                .map(|path| path.to_string())
                .collect();
            let mut execution = ToolExecution::succeeded(
                format!(
                    "rebuilt proposal committed: {} file(s) merged; parent verification required",
                    applied_paths.len()
                ),
                Vec::new(),
            );
            execution.side_effect_started = !written.is_empty() || !deleted.is_empty();
            execution.details = Some(serde_json::json!({
                "planDigest": digest,
                "rebuilt": true,
                "written": written,
                "deleted": deleted,
                "conflicts": [],
            }));
            Ok(execution)
        })();
        let execution = match outcome {
            Ok(execution) => execution,
            Err(error) => {
                let rollback = roll_back_merge(&applied);
                let (claims_released, claims_failed) = self.release_claims(&claims);
                let (outcome_kind, side_effect_started, error_class, word) = if rollback.complete()
                    && claims_failed.is_empty()
                {
                    (
                        pet_kernel::Outcome::Failed,
                        false,
                        pet_kernel::ErrorClass::InvalidInput,
                        "the merge failed and was rolled back",
                    )
                } else if rollback.complete() {
                    (
                        pet_kernel::Outcome::OutcomeUnknown,
                        true,
                        pet_kernel::ErrorClass::InternalError,
                        "the merge failed, the files were rolled back, and a result claim could NOT be given back",
                    )
                } else {
                    (
                        pet_kernel::Outcome::OutcomeUnknown,
                        true,
                        pet_kernel::ErrorClass::InternalError,
                        "the merge failed and could NOT be fully rolled back",
                    )
                };
                let mut execution = ToolExecution::not_started(
                    error_class,
                    format!(
                        "{word}: {error} ({} file(s) put back, {} could not be)",
                        rollback.restored.len(),
                        rollback.failed.len()
                    ),
                );
                execution.outcome = outcome_kind;
                execution.side_effect_started = side_effect_started;
                let details = serde_json::json!({
                    "planDigest": digest,
                    "rebuilt": true,
                    "rollback": rollback.restored,
                    "rollbackFailed": rollback.failed,
                    "claimsReleased": claims_released,
                    "claimsFailed": claims_failed,
                });
                execution.details = Some(details);
                execution
            }
        };
        execution
    }

    /// Gives a **failed** merge batch back: its claims, and only those.
    ///
    /// One group transaction in the store, and the `WHERE merge_committed_at IS NULL` inside it is
    /// what keeps a result that really was merged untouched by a later failure of another batch.
    fn release_claims(
        &self,
        claims: &[(TaskId, u64)],
    ) -> (Vec<serde_json::Value>, Vec<serde_json::Value>) {
        let entries: Vec<pet_store::tasks::MergeEntry> = claims
            .iter()
            .map(|(task_id, revision)| {
                pet_store::tasks::MergeEntry::new(task_id.clone(), *revision)
            })
            .collect();
        let released: Vec<serde_json::Value> = claims
            .iter()
            .rev()
            .map(|(task_id, revision)| {
                serde_json::json!({"taskId": task_id, "resultRevision": revision})
            })
            .collect();
        match &self.store {
            None => (released, Vec::new()),
            Some(store) => match store.release_merge_results(&entries) {
                Ok(()) => (released, Vec::new()),
                Err(error) => (
                    Vec::new(),
                    vec![serde_json::json!({"error": error.to_string()})],
                ),
            },
        }
    }

    pub fn list(&self, parent_turn_id: &str) -> Vec<ChildState> {
        self.parents
            .lock()
            .expect("task state")
            .get(parent_turn_id)
            .map(|state| {
                state
                    .children
                    .values()
                    .map(|slot| slot.state.clone())
                    .collect()
            })
            .unwrap_or_default()
    }

    pub fn child(&self, task_id: &str) -> Option<ChildState> {
        self.parents
            .lock()
            .expect("task state")
            .values()
            .find_map(|state| state.children.get(task_id).map(|slot| slot.state.clone()))
    }

    /// Why this child's settlement is still not written down, if its last durable attempt failed.
    ///
    /// `Some` means the child is **deliberately** left non-terminal: its record could not be
    /// written, so publishing a terminal phase, its result line and its budget refund over that
    /// would state a fact the store does not have. The text is the store's own refusal (or the
    /// conflict), so the operator sees the reason instead of a `settled` that only exists in RAM.
    ///
    /// A settlement that could not be written is retried by the paths that already settle this
    /// child — the parent's stop and its turn end — and by the restart pass, which reads the row
    /// that is still live.
    pub fn settlement_failure(&self, task_id: &str) -> Option<String> {
        self.parents
            .lock()
            .expect("task state")
            .values()
            .find_map(|state| {
                state
                    .children
                    .get(task_id)
                    .and_then(|slot| slot.pending_settle.as_ref())
                    .and_then(|pending| pending.failure.clone())
            })
    }

    /// The result of one child, as the parent (or the UI) sees it: summary plus references.
    pub fn read(&self, task_id: &str) -> Option<TaskResult> {
        self.child(task_id).and_then(|state| state.result)
    }

    /// One parent turn's task history: what this process still holds, plus the merges its
    /// **durable claims** prove (F3B C3 review).
    ///
    /// Why the second half exists: a merge committed after this turn's state was reclaimed had
    /// only `consumed_at` to show for itself, so `events()` (and every fold built on it) dropped
    /// an F0 fact — "this result was merged into the parent tree". The claim is the same fact
    /// domain (it is written by that very commit, once per result, only after every file
    /// landed), so the equivalent `Merged` event is derived from it: same task, same revision,
    /// the result's own changed paths, and the claim's own timestamp.
    ///
    /// The in-memory events win when both exist: a plan committed by this process already
    /// pushed its `Merged` line, and this must not add a second one.
    pub fn events(&self, parent_turn_id: &str) -> Vec<TaskEvent> {
        let mut events = self
            .parents
            .lock()
            .expect("task state")
            .get(parent_turn_id)
            .map(|state| state.events.clone())
            .unwrap_or_default();
        for derived in self.durable_merged_events(parent_turn_id) {
            let already = events.iter().any(|event| {
                event.kind == TaskEventKind::Merged
                    && event.task_id == derived.task_id
                    && event.result_revision == derived.result_revision
            });
            if !already {
                events.push(derived);
            }
        }
        events
    }

    /// The `Merged` events a turn's durable claims imply, oldest claim first.
    ///
    /// A row with no readable `changed_paths` still gets a line — it just says the paths were
    /// not recorded instead of inventing them. History that explains itself beats history that
    /// is silently missing.
    fn durable_merged_events(&self, parent_turn_id: &str) -> Vec<TaskEvent> {
        let Some(store) = self.store.as_ref() else {
            return Vec::new();
        };
        let Ok(rows) = store.task_results(parent_turn_id) else {
            return Vec::new();
        };
        let sessions: BTreeMap<String, String> = store
            .task_children(parent_turn_id)
            .unwrap_or_default()
            .into_iter()
            .map(|row| (row.task_id, row.child_session_id))
            .collect();
        let mut merged: Vec<(String, TaskEvent)> = Vec::new();
        for row in rows {
            // Only the **success credential** counts (F3B C3 review). `consumed_at` is a claim: a
            // commit that failed after taking it — and whose claim release also failed — leaves
            // it behind, and deriving a merge line from that would report a merge that never
            // happened.
            let Some(merged_at) = row.merge_committed_at.as_deref() else {
                continue;
            };
            let changed: Vec<ChangedPath> =
                serde_json::from_str(&row.changed_paths).unwrap_or_default();
            let note = if changed.is_empty() {
                "merged into the parent tree (this result recorded no changed paths)".to_string()
            } else {
                let listed: Vec<String> =
                    changed.iter().map(|change| change.path.clone()).collect();
                format!(
                    "merged into the parent tree: {} file(s) [{}]",
                    listed.len(),
                    listed.join(", ")
                )
            };
            let at_ms = pet_kernel::time::parse_rfc3339_millis(merged_at)
                .map(|value| value as u64)
                .unwrap_or(0);
            merged.push((
                merged_at.to_string(),
                TaskEvent {
                    kind: TaskEventKind::Merged,
                    task_id: row.task_id.clone(),
                    parent_turn_id: row.parent_turn_id.clone(),
                    child_session_id: sessions.get(&row.task_id).cloned().unwrap_or_default(),
                    result_revision: row.result_revision,
                    at_ms,
                    units: 0,
                    note: Some(note),
                },
            ));
        }
        merged.sort_by(|left, right| left.0.cmp(&right.0));
        merged.into_iter().map(|(_, event)| event).collect()
    }

    /// Cancels one child. The caller still has to wait for its result to be drained — "asked" is
    /// not "stopped", and that distinction is [`TaskService::cancel_parent`]'s.
    pub fn cancel(&self, task_id: &str) -> bool {
        self.request_cancel(task_id, "task.cancel")
    }

    /// The one way a child's cancel token is tripped. Both the model's `task.cancel` tool and the
    /// product's `task.cancel` RPC go through here, so there is exactly one place that can start a
    /// stop and exactly one reason vocabulary for it.
    fn request_cancel(&self, task_id: &str, reason: &str) -> bool {
        // A child that is still queued never ran: stopping it is a cancellation with a
        // `not started` summary, and it must not free a slot it never held.
        if self.cancel_queued(task_id, reason) {
            return true;
        }
        let parents = self.parents.lock().expect("task state");
        let Some(slot) = parents
            .values()
            .find_map(|state| state.children.get(task_id))
        else {
            return false;
        };
        slot.cancel
            .cancel(reason, &pet_kernel::time::now_rfc3339_millis())
    }

    /// The facts a cancel or a read is checked against: the child, and **who owns it**.
    ///
    /// Ownership is the pair `(parentTurnId, parentSessionId)` recorded at spawn. A caller that
    /// names another turn is refused here rather than filtered later: a child has exactly one
    /// parent turn, so "somebody else's child" is never a wildcard.
    pub fn child_of(
        &self,
        parent_turn_id: &str,
        parent_session_id: &str,
        task_id: &str,
    ) -> Result<ChildState, TaskError> {
        let parents = self.parents.lock().expect("task state");
        let Some(child) = parents
            .values()
            .find_map(|state| state.children.get(task_id))
            .map(|slot| slot.state.clone())
        else {
            return Err(TaskError::UnknownTask(task_id.to_string()));
        };
        if child.parent_turn_id != parent_turn_id {
            return Err(TaskError::NotYourChild {
                task_id: child.task_id.clone(),
                parent_turn_id: child.parent_turn_id.clone(),
            });
        }
        // The recorded session is empty only for a child folded out of the durable record instead
        // of spawned by this process. There the turn is the whole evidence there is, and refusing
        // on a field the record never held would make a legitimate stop impossible.
        if !child.parent_session_id.is_empty() && child.parent_session_id != parent_session_id {
            return Err(TaskError::NotYourChild {
                task_id: child.task_id.clone(),
                parent_turn_id: child.parent_turn_id.clone(),
            });
        }
        Ok(child)
    }

    /// Stops **one** child of one parent turn, and answers what the service could prove.
    ///
    /// This is the product's per-child stop. It is the same sequence a parent stop runs, narrowed
    /// to one child and never touching the turn: request the cancel through the child's own token
    /// ([`TaskService::request_cancel`] — the model tool uses the same call), end the processes it
    /// registered, wait a bounded time for the child to settle itself, and — if it did not —
    /// record the truth rather than leave a row that keeps saying "running".
    ///
    /// `accepted` is about the **request**; `settled`/`drained`/`quiescent` are about what
    /// happened afterwards. A child that already reached a terminal phase is refused with
    /// `already_settled` and its own phase, because "nothing to stop" and "stopped now" must not
    /// look alike in the UI.
    pub async fn cancel_child(
        &self,
        parent_turn_id: &str,
        parent_session_id: &str,
        task_id: &str,
        reason: &str,
    ) -> Result<ChildCancelOutcome, TaskError> {
        let child = self.child_of(parent_turn_id, parent_session_id, task_id)?;
        let phase_before = child.phase.as_str().to_string();
        if child.phase == ChildPhase::Queued {
            // Nothing ran and nothing was reserved, so there is nothing to drain: the row is
            // closed as a cancellation and the queue moves on without it.
            self.cancel_queued(task_id, reason);
            let after = self
                .child(task_id)
                .ok_or_else(|| TaskError::UnknownTask(task_id.to_string()))?;
            return Ok(ChildCancelOutcome {
                task_id: task_id.to_string(),
                parent_turn_id: after.parent_turn_id.clone(),
                accepted: true,
                reason: "cancel_requested".to_string(),
                phase_before,
                phase: after.phase.as_str().to_string(),
                cancel_requested: true,
                settled: true,
                drained: true,
                quiescent: true,
                processes_still_running: Vec::new(),
                note: "this child had not started yet (it was waiting for a slot): nothing ran \
                       and no request was spent"
                    .to_string(),
            });
        }
        if child.phase.is_terminal() {
            return Ok(ChildCancelOutcome {
                task_id: task_id.to_string(),
                parent_turn_id: child.parent_turn_id.clone(),
                accepted: false,
                reason: "already_settled".to_string(),
                phase_before: phase_before.clone(),
                phase: phase_before,
                cancel_requested: false,
                settled: true,
                drained: true,
                quiescent: true,
                processes_still_running: Vec::new(),
                note: match &child.result {
                    Some(result) => format!(
                        "this child had already settled as `{}` before the cancel arrived: {}",
                        result.kind.as_str(),
                        result.summary
                    ),
                    None => "this child had already settled before the cancel arrived".to_string(),
                },
            });
        }
        let (token, limits, done) = {
            let mut parents = self.parents.lock().expect("task state");
            let Some(slot) = parents
                .values_mut()
                .find_map(|state| state.children.get_mut(task_id))
            else {
                return Err(TaskError::UnknownTask(task_id.to_string()));
            };
            (slot.cancel.clone(), slot.limits.clone(), slot.done.take())
        };
        let requested = token.cancel(reason, &pet_kernel::time::now_rfc3339_millis());
        let mut still_running = self.processes.terminate(Some(task_id));

        // A bounded drain of *this* child: the same bound a parent stop uses, because the runner
        // that ignores its token is the same runner.
        let drained = match done {
            Some(done) => tokio::time::timeout(SUBTASK_CANCEL_DRAIN, done)
                .await
                .is_ok(),
            // No handle means the child was already handed to somebody else's drain; waiting is
            // not possible and not useful, and the phase check below still answers the truth.
            None => self
                .child(task_id)
                .map(|child| child.phase.is_terminal())
                .unwrap_or(false),
        };
        if !drained {
            self.settle_abandoned(
                &task_id.to_string(),
                &token,
                &limits,
                "the child was cancelled",
            );
        }
        still_running.extend(self.processes.still_running_for(task_id));
        still_running.sort();
        still_running.dedup();
        let after = self
            .child(task_id)
            .ok_or_else(|| TaskError::UnknownTask(task_id.to_string()))?;
        let settled = after.phase.is_terminal();
        Ok(ChildCancelOutcome {
            task_id: task_id.to_string(),
            parent_turn_id: after.parent_turn_id.clone(),
            accepted: true,
            reason: "cancel_requested".to_string(),
            phase_before,
            phase: after.phase.as_str().to_string(),
            cancel_requested: requested,
            settled,
            drained,
            quiescent: settled && still_running.is_empty(),
            processes_still_running: still_running,
            note: if drained {
                "the cancel was requested and the child settled within the drain".to_string()
            } else {
                format!(
                    "the cancel was requested but the child did not settle within {} ms; it is \
                     recorded as {} and its side effects may still be running",
                    SUBTASK_CANCEL_DRAIN.as_millis(),
                    after.phase.as_str()
                )
            },
        })
    }

    /// Records a child that outlived its own cancellation, so a stop never leaves a fake busy row.
    ///
    /// `cancelled` when nothing of it survives, `unknown` when a registered process cannot prove
    /// it stopped — writing "cancelled" over a live process would be a claim the service cannot
    /// back. Quiescence stays a question for the process registry, not for this record.
    fn settle_abandoned(
        &self,
        task_id: &TaskId,
        token: &CancelToken,
        limits: &ChildLimits,
        cause: &str,
    ) {
        let prefix = format!("{task_id}:");
        let mine: Vec<String> = self
            .processes
            .still_running()
            .into_iter()
            .filter(|line| line.starts_with(&prefix))
            .collect();
        let (kind, summary) = if mine.is_empty() {
            (
                ResultKind::Cancelled,
                format!(
                    "{cause} while this child was still running; the child has not settled but no \
                     process of it is running any more, so it is recorded as cancelled rather than \
                     left looking busy"
                ),
            )
        } else {
            (
                ResultKind::Unknown,
                format!(
                    "{cause}, but this child did not stop: {} process(es) it registered could not \
                     prove they stopped ({}). Its side effects are unknown and it is never re-run",
                    mine.len(),
                    mine.join("; ")
                ),
            )
        };
        self.settle(
            task_id,
            ChildRunOutcome::failed(""),
            token,
            limits,
            Some((kind, summary)),
            "",
        );
    }

    /// One child as the product's subtask view reads it: phase, the two time bounds as resolved,
    /// how much of the tool allowance is gone, **the child's own tool calls**, and its result.
    ///
    /// Deliberately not [`TaskService::tree`]: that one answers the *model* (`task.list`), and a
    /// child's per-call log does not belong in the parent's context. Same facts, two audiences.
    pub fn child_view(&self, task_id: &str) -> Option<serde_json::Value> {
        let parents = self.parents.lock().expect("task state");
        let slot = parents
            .values()
            .find_map(|state| state.children.get(task_id))?;
        let child = &slot.state;
        // The child's own identity, composed the same way `spawn` composes it
        // (`namespaced_child_id("branch", child_session_id, task_id)`), so a client can subscribe
        // to the child's own event stream (an expanded row showing live progress) without the
        // server having to invent a second identity source.
        let child_identity = serde_json::json!({
            "sessionId": child.child_session_id,
            "branchId": crate::tasks::model::namespaced_child_id(
                "branch",
                &child.child_session_id,
                &child.task_id,
            ),
        });
        Some(serde_json::json!({
            "taskId": child.task_id,
            "parentTurnId": child.parent_turn_id,
            "childSessionId": child.child_session_id,
            "childIdentity": child_identity,
            "workspaceMode": child.workspace_mode.as_str(),
            "phase": child.phase.as_str(),
            "detached": slot.detached,
            "reservedRequests": child.reserved_requests,
            // The execution-time snapshot, the same object `tree` carries: `taskReadResult`
            // requires both, and the live and durable answers must not be two shapes.
            "role": slot.identity.role_view(),
            "identity": slot.identity.identity_view(),
            // `0` is not an instant: these booleans say which zero it is. A live child always
            // knows the bounds it was resolved under (`timeLimitsKnown`), unlike a durable row
            // written before those columns existed.
            "timeLimitsKnown": true,
            "wallClockMs": child.wall_clock_ms,
            "wallClockUnlimited": child.wall_clock_ms == 0,
            "toolTimeMs": child.tool_time_ms,
            "toolTimeUnlimited": child.tool_time_ms == 0,
            "toolTimeSpentMs": slot.limits.tool.spent_ms(),
            "toolTimeExhausted": slot.limits.tool.tripped(),
            "toolCalls": slot
                .limits
                .tool
                .calls()
                .iter()
                .map(|call| call.to_view())
                .collect::<Vec<_>>(),
            // A live child's calls are read from the running record, so "none" here really is
            // "it has called nothing yet" — the opposite of the durable read, where an empty
            // list means the log is gone (FEIYU §16.7: 空列表不许冒充"一次都没调").
            "toolCallsKnown": true,
            "toolCallsTruncated": slot.limits.tool.call_count()
                >= crate::tasks::model::MAX_RECORDED_TOOL_CALLS,
            "result": child.result.as_ref().map(|result| result.to_view()),
        }))
    }

    /// The parent's cancellation sequence, in order, with the drain awaited.
    pub async fn cancel_parent(&self, parent_turn_id: &str) -> QuiescenceReport {
        self.cancel_children(parent_turn_id, &[]).await
    }

    /// The same sequence, for every non-terminal child **except** `keep` (the ones a turn's
    /// normal end deliberately lets continue — detached children).
    ///
    /// `cancel_parent` is this with an empty `keep`. The split exists because the policy is a
    /// fact about **one child**, not about the turn: a detached sibling continuing must not
    /// turn its plain brother into background work nobody will collect.
    async fn cancel_children(&self, parent_turn_id: &str, keep: &[TaskId]) -> QuiescenceReport {
        // A stop closes the turn: nothing of it may start afterwards, queued children included.
        self.cancel_children_with_reason(parent_turn_id, keep, "parent cancelled", true)
            .await
    }

    /// The same, with the reason the token records (the first requester owns it) and the
    /// decision of whether this sequence **closes** the turn's dispatch.
    ///
    /// A stop closes it (`true`). A normal end that keeps detached work open leaves it open
    /// (`false`): the children kept here are already accepted, and the queued ones among them
    /// need the admission gate the closed flag would slam shut.
    async fn cancel_children_with_reason(
        &self,
        parent_turn_id: &str,
        keep: &[TaskId],
        reason: &str,
        close_dispatch: bool,
    ) -> QuiescenceReport {
        let kept = |task_id: &TaskId| keep.iter().any(|item| item == task_id);
        let mut report = QuiescenceReport {
            parent_turn_id: parent_turn_id.to_string(),
            ..QuiescenceReport::default()
        };
        // F3 Task 2: children still **queued** never ran, so they are settled as `not started`
        // rather than being handed a cancel token they have no run to interrupt — and they are
        // closed **before** the running ones are stopped, so a slot that frees during this stop
        // cannot admit one of them into a turn that is being cancelled. A kept child stays in
        // the queue instead (a normal end leaves detached work exactly there, to be admitted).
        // The Stop path keeps its exact wording: this extraction must not change a user-visible
        // settlement line. A turn that merely **ended** says so instead.
        let queued_reason = if reason == "parent cancelled" {
            "the parent turn was cancelled before this child got a slot"
        } else {
            "the parent turn ended before this child got a slot"
        };
        self.drain_queue(parent_turn_id, queued_reason, keep);
        let (tokens, mut handles, ids) = {
            let mut parents = self.parents.lock().expect("task state");
            let Some(state) = parents.get_mut(parent_turn_id) else {
                return report;
            };
            if close_dispatch {
                state.dispatch_open = false;
                report.dispatch_closed = true;
            }
            let mut tokens = Vec::new();
            let mut handles = Vec::new();
            let mut ids = Vec::new();
            for (task_id, slot) in state.children.iter_mut() {
                if kept(task_id) {
                    continue;
                }
                ids.push(task_id.clone());
                if !slot.state.phase.is_terminal() {
                    tokens.push(slot.cancel.clone());
                }
                if let Some(done) = slot.done.take() {
                    handles.push(done);
                }
            }
            (tokens, handles, ids)
        };
        report.cancel_requested = tokens.len();
        for token in &tokens {
            token.cancel(reason, &pet_kernel::time::now_rfc3339_millis());
        }
        for task_id in &ids {
            let survivors = self.processes.terminate(Some(task_id));
            report.processes_still_running.extend(survivors);
        }
        report.processes_registered = self.processes.len();

        // A bounded drain: a runner that ignores its token has to turn into `quiescent: false`,
        // not into a parent that never returns.
        let drained = tokio::time::timeout(SUBTASK_CANCEL_DRAIN, async {
            for done in handles.drain(..) {
                let _ = done.await;
            }
        })
        .await;
        let drained_in_time = drained.is_ok();

        // A child that outlived its own cancellation must not stay `running` forever: a row
        // that keeps saying "still busy" after the user pressed stop is exactly the fake busy
        // this lane exists to end. It is recorded now, with the truth in its own summary —
        // `unknown` when a process of it cannot prove it stopped (its side effects may or may
        // not have happened), `cancelled` when nothing of it survives. Quiescence is still
        // decided by the processes, not by this record, so a stubborn process cannot be
        // reported as quiet by being written down.
        let abandoned: Vec<(TaskId, CancelToken, ChildLimits)> = {
            let parents = self.parents.lock().expect("task state");
            parents
                .get(parent_turn_id)
                .map(|state| {
                    state
                        .children
                        .iter()
                        .filter(|(task_id, slot)| !slot.state.phase.is_terminal() && !kept(task_id))
                        .map(|(task_id, slot)| {
                            (task_id.clone(), slot.cancel.clone(), slot.limits.clone())
                        })
                        .collect()
                })
                .unwrap_or_default()
        };
        let abandoned_note = if reason == "parent cancelled" {
            "the parent turn was cancelled"
        } else {
            "the parent turn ended while this child was still running"
        };
        for (task_id, token, limits) in abandoned {
            self.settle_abandoned(&task_id, &token, &limits, abandoned_note);
        }
        // A settlement the store refused is still owed, and a cancel is exactly where a turn's
        // last chance to write one arrives. The same record is retried — never a re-decision from
        // the cancel token — so a child that committed before the stop is not rewritten as
        // cancelled. It is also the retry a caller can drive afterwards, explicitly.
        let _ = self.retry_pending_settlements(parent_turn_id);

        {
            let mut parents = self.parents.lock().expect("task state");
            if let Some(state) = parents.get_mut(parent_turn_id) {
                // Only the reservations of children whose record is **written** go back here.
                // A child whose settlement was refused is still open in the store: its
                // reservation is the one number that says the work is still on this turn's books,
                // and sweeping it away would refund a settlement that does not exist — the pool
                // reporting those requests free while the row still says `running` (Astra).
                let still_open: Vec<TaskId> = state
                    .children
                    .iter()
                    .filter(|(_, slot)| !slot.state.phase.is_terminal() || slot.settle_in_flight)
                    .map(|(task_id, _)| task_id.clone())
                    .collect();
                report.released_requests = {
                    let mut pool = state.pool.lock().expect("budget pool");
                    let outstanding: Vec<TaskId> =
                        pool.ledger().reserved_by_child.keys().cloned().collect();
                    outstanding
                        .into_iter()
                        .filter(|task_id| !still_open.contains(task_id))
                        .map(|task_id| pool.refund(&task_id))
                        .sum()
                };
                report.settled = state
                    .children
                    .values()
                    .filter(|slot| slot.state.phase.is_terminal())
                    .count();
                report.results_drained = state
                    .children
                    .values()
                    .filter(|slot| slot.state.result.is_some())
                    .count();
                report.quiescent = drained_in_time
                    && state
                        .children
                        .values()
                        .all(|slot| slot.state.phase.is_terminal());
            }
        }
        report
            .processes_still_running
            .extend(self.processes.still_running());
        report.processes_still_running.sort();
        report.processes_still_running.dedup();
        if !report.processes_still_running.is_empty() {
            report.quiescent = false;
        }
        report
    }

    /// What the parent must do with whatever is still running when it ends (§16.3).
    pub async fn finish_parent(
        &self,
        parent_turn_id: &str,
        finish: ParentFinish,
    ) -> Result<ParentFinishReport, TaskError> {
        let running: Vec<TaskId> = self
            .list(parent_turn_id)
            .into_iter()
            .filter(|child| !child.phase.is_terminal())
            .map(|child| child.task_id)
            .collect();
        match finish {
            ParentFinish::CancelRemaining => {
                let quiescence = self.cancel_parent(parent_turn_id).await;
                Ok(ParentFinishReport {
                    cancelled: running,
                    continued: Vec::new(),
                    released_requests: quiescence.released_requests,
                    quiescent: quiescence.quiescent,
                })
            }
            ParentFinish::BackgroundGoal {
                authorized_by_user: false,
            } => {
                if running.is_empty() {
                    return Ok(ParentFinishReport {
                        continued: Vec::new(),
                        quiescent: true,
                        ..ParentFinishReport::default()
                    });
                }
                Err(TaskError::BackgroundNotAuthorized { tasks: running })
            }
            ParentFinish::BackgroundGoal {
                authorized_by_user: true,
            } => {
                // The policy is per child. Every non-terminal **detached** child continues —
                // running ones keep their slot, queued ones wait for one — because the user's
                // school authorized exactly that work. Every other non-terminal child (a plain
                // sibling) is cancelled through the same sequence a stop uses. Dispatch is not
                // closed here: the queued children kept below are admitted by `admit_next` as
                // slots free, which is the whole point of keeping them.
                let (continued, cancelled) = {
                    let parents = self.parents.lock().expect("task state");
                    let mut continued = Vec::new();
                    let mut cancelled = Vec::new();
                    if let Some(state) = parents.get(parent_turn_id) {
                        for (task_id, slot) in &state.children {
                            if slot.state.phase.is_terminal() {
                                continue;
                            }
                            if slot.detached {
                                continued.push(task_id.clone());
                            } else {
                                cancelled.push(task_id.clone());
                            }
                        }
                    }
                    (continued, cancelled)
                };
                let quiescence = self
                    .cancel_children_with_reason(
                        parent_turn_id,
                        &continued,
                        "the parent turn ended",
                        false,
                    )
                    .await;
                let quiescent = quiescence.quiescent && continued.is_empty();
                Ok(ParentFinishReport {
                    cancelled,
                    continued,
                    released_requests: quiescence.released_requests,
                    quiescent,
                })
            }
        }
    }

    /// What a parent's **normal** end does with its children (F3B Task C1, design §14.1).
    ///
    /// One question decides it: does this turn still hold a **detached** child that has not
    /// finished? A detached child was started under the user's authorization (the fish school is
    /// on — [`TaskService::spawn`] refuses the flag otherwise), and the parent's normal delivery
    /// neither waits for it nor cancels it. That holds for a child still `running` **and** for
    /// one that never got a slot: the turn ending is not the user pressing Stop, so the queued
    /// one stays in the queue and [`TaskService::admit_next`] starts it as capacity frees.
    /// Everything else keeps the old default, `CancelRemaining`.
    ///
    /// The authorization comes from the **durable marker**, not from today's configuration: a
    /// user who switches the school off after spawning has not asked for the child they already
    /// started to be killed — stopping work is what the Stop action is for, and it still takes
    /// every child, detached or not.
    ///
    /// This never releases the pool: a detached child that is still waiting or still running can
    /// still spend it, and [`TaskService::end_turn`] keeps the state for exactly that reason.
    pub async fn finish_after_terminal(
        self: &Arc<Self>,
        parent_turn_id: &str,
    ) -> ParentFinishReport {
        let detached_live = {
            let parents = self.parents.lock().expect("task state");
            parents
                .get(parent_turn_id)
                .map(|state| {
                    // A turn whose dispatch is already closed was **stopped**: the stop path
                    // (`cancel_parent`) closed it and tripped every token, including the
                    // detached children's. Background authorization must not be granted after
                    // that — a second, more permissive verdict on the same turn is exactly how
                    // "I pressed stop but the background kept burning" happens.
                    if !state.dispatch_open {
                        return Vec::new();
                    }
                    state
                        .children
                        .iter()
                        .filter(|(_, slot)| !slot.state.phase.is_terminal() && slot.detached)
                        .map(|(task_id, _)| task_id.clone())
                        .collect::<Vec<TaskId>>()
                })
                .unwrap_or_default()
        };
        let finish = if detached_live.is_empty() {
            ParentFinish::CancelRemaining
        } else {
            // The single background-authorization seam this design allows. `authorized_by_user`
            // is literally true: the detach was only writable while the school was on, and the
            // school is a user switch.
            ParentFinish::BackgroundGoal {
                authorized_by_user: true,
            }
        };
        let report = match self.finish_parent(parent_turn_id, finish).await {
            Ok(report) => report,
            Err(_error) => {
                // A finish is not allowed to fail the turn that already delivered: report what
                // was left running rather than pretending the tree was closed.
                return ParentFinishReport {
                    cancelled: Vec::new(),
                    continued: detached_live,
                    released_requests: 0,
                    quiescent: false,
                };
            }
        };
        if !report.continued.is_empty() {
            // The siblings this finish cancelled (and any child that settled while it ran) may
            // have freed slots. The kept children are admitted here; waiting for "the next
            // settle" would strand a queue that has no running sibling left to trigger it.
            self.admit_next(parent_turn_id);
        }
        report
    }

    /// Settles what a **previous owner** of this store left unfinished, and re-runs nothing.
    ///
    /// This belongs at the one moment a process becomes the owner of a store — the start of
    /// [`crate::Harness::open`], after the store lease is held — and it answers one question per
    /// row: *is the work this row describes alive in this process?*
    ///
    /// That question is not "does this service hold the child": a second service on the same store
    /// holds nothing and would then call the first one's live child `unknown`. The evidence is the
    /// store's process-local live registry, which every service sharing the store writes into when
    /// a child starts and clears when it settles — the one fact no query can answer, and one that
    /// starts empty in a new process (which is exactly why a new process' pass settles the previous
    /// process' leftovers). This service's own non-terminal slots are added as a second opinion;
    /// they are never the only one.
    ///
    /// Errors are **returned**: a pass that could not read or write the record has not settled
    /// anything, and reporting a healthy start over it is how rows keep saying `running` for days.
    ///
    /// Infallible wrapper over [`TaskService::reconcile_after_restart_checked`], for callers that
    /// have no way to act on a store error. The failure is reported in
    /// [`RestartReport::failure`], never swallowed silently; the production entry point uses the
    /// checked form and fails the open.
    pub fn reconcile_after_restart(&self) -> RestartReport {
        match self.reconcile_after_restart_checked() {
            Ok(report) => report,
            Err(error) => RestartReport {
                failure: Some(error.to_string()),
                ..RestartReport::default()
            },
        }
    }

    /// [`TaskService::reconcile_after_restart`], with the store's refusal as an error.
    pub fn reconcile_after_restart_checked(&self) -> Result<RestartReport, pet_store::StoreError> {
        let mut report = RestartReport::default();
        let Some(store) = &self.store else {
            return Ok(report);
        };
        // What is alive *here*, read once: the store's registry (shared by every service on this
        // store) plus this service's own non-terminal slots.
        let mut live: BTreeSet<TaskId> = store.task_live_ids().into_iter().collect();
        {
            let parents = self.parents.lock().expect("task state");
            live.extend(
                parents
                    .values()
                    .flat_map(|state| state.children.iter())
                    .filter(|(_, slot)| !slot.state.phase.is_terminal())
                    .map(|(task_id, _)| task_id.clone()),
            );
        }
        for (row, generation) in store.task_unsettled_runs()? {
            if live.contains(&row.task_id) {
                report.kept_live.push(row.task_id);
                continue;
            }
            let now = pet_kernel::time::now_rfc3339_millis();
            // `queued` is not an unknown side effect: nothing ran, so the honest terminal is
            // "never started". The slot it was waiting for can only be granted by the process
            // that queued it, and that process is gone.
            if row.state == "queued" {
                let result = TaskResultRow {
                    task_id: row.task_id.clone(),
                    parent_turn_id: row.parent_turn_id.clone(),
                    result_revision: generation.max(pet_store::tasks::FIRST_RUN_GENERATION),
                    kind: ResultKind::Cancelled.as_str().to_string(),
                    summary: "this child was still queued for a slot when the previous process \
                              ended: it never started, nothing ran and no request was spent"
                        .to_string(),
                    result_ref: format!(
                        "task-result://{}/{}",
                        row.task_id,
                        generation.max(pet_store::tasks::FIRST_RUN_GENERATION)
                    ),
                    artifact_refs: "[]".to_string(),
                    verification_state: VerificationState::Unverified.as_str().to_string(),
                    base_digest: String::new(),
                    changed_paths: "[]".to_string(),
                    requests_used: 0,
                    recorded_at: now.clone(),
                    consumed_at: None,
                    merge_committed_at: None,
                    merge_claim_at: None,
                };
                match store.task_settle_run(&row.task_id, generation, "settled", result, &now)? {
                    pet_store::tasks::SettleOutcome::Written => {
                        report.not_started.push(row.task_id)
                    }
                    pet_store::tasks::SettleOutcome::Conflict => report.kept_live.push(row.task_id),
                }
                continue;
            }
            // A kill can land between the result write and the state write. In that window the
            // child is still `running` while its result is already durable — and the result is
            // the stronger fact: writing `unknown` over it would replace a known outcome
            // (committed / failed / cancelled) with a guess the user would act on differently.
            let recorded = store
                .task_results(&row.parent_turn_id)?
                .into_iter()
                .filter(|result| result.task_id == row.task_id)
                .max_by_key(|result| result.result_revision);
            if let Some(result) = recorded {
                let state = ResultKind::parse(&result.kind)
                    .map(|kind| kind.as_str().to_string())
                    .unwrap_or_else(|| result.kind.clone());
                if store.task_retire_run(&row.task_id, generation, &state, &now)? {
                    report.recovered.push(row.task_id);
                } else {
                    // The row moved on between the read and the write: somebody is holding it
                    // live after all, and calling that a settlement would be a second story.
                    report.kept_live.push(row.task_id);
                }
                continue;
            }
            let result = TaskResultRow {
                task_id: row.task_id.clone(),
                parent_turn_id: row.parent_turn_id.clone(),
                result_revision: generation.max(pet_store::tasks::FIRST_RUN_GENERATION),
                kind: ResultKind::Unknown.as_str().to_string(),
                summary: "this child was still running when the previous process ended; its side \
                          effects are unknown and it was not restarted"
                    .to_string(),
                result_ref: format!(
                    "task-result://{}/{}",
                    row.task_id,
                    generation.max(pet_store::tasks::FIRST_RUN_GENERATION)
                ),
                artifact_refs: "[]".to_string(),
                verification_state: VerificationState::Unverified.as_str().to_string(),
                base_digest: String::new(),
                changed_paths: "[]".to_string(),
                requests_used: 0,
                recorded_at: now.clone(),
                consumed_at: None,
                merge_committed_at: None,
                merge_claim_at: None,
            };
            match store.task_settle_run(&row.task_id, generation, "unknown", result, &now)? {
                pet_store::tasks::SettleOutcome::Written => report.unknown.push(row.task_id),
                pet_store::tasks::SettleOutcome::Conflict => report.kept_live.push(row.task_id),
            }
        }
        // `report.rerun` stays empty on purpose: nothing in this method resumes a child.
        Ok(report)
    }

    /// Folds one parent's task history. The parent phase is the loop's fact, passed in.
    pub fn fold_parent(
        &self,
        parent_turn_id: &str,
        parent: crate::tasks::fold::ParentPhase,
    ) -> crate::tasks::fold::TaskFold {
        let events = self.events(parent_turn_id);
        crate::tasks::fold::fold(
            &events,
            parent,
            self.projected_ledger(parent_turn_id)
                .and_then(|ledger| ledger.limit),
        )
    }

    /// Marks one result as consumed by the parent's delivery (durable receipt).
    pub fn mark_consumed(&self, task_id: &str, result_revision: u64) -> bool {
        let Some(store) = &self.store else {
            return false;
        };
        store
            .task_mark_consumed(
                task_id,
                result_revision,
                &pet_kernel::time::now_rfc3339_millis(),
            )
            .unwrap_or(false)
    }

    pub fn workspace_digest(root: &Path) -> String {
        tree_digest(root)
    }

    /// The changed-path list of one child, computed from its snapshot against its base.
    pub fn changes_of(ctx: &ChildRunContext, after_root: &Path) -> Vec<ChangedPath> {
        let after = file_shas(after_root);
        diff_snapshots(&ctx.base, &after, &ctx.allowed_paths)
    }

    /// The process registry children register into. Exposed so a caller can see how many
    /// processes the machinery is holding, which is the fact behind `quiescent`.
    pub fn processes(&self) -> &ProcessRegistry {
        &self.processes
    }

    pub fn ledger(&self, parent_turn_id: &str) -> Option<SpendLedger> {
        self.parents
            .lock()
            .expect("task state")
            .get(parent_turn_id)
            .map(|state| state.pool.lock().expect("budget pool").ledger())
    }

    pub fn pool(&self, parent_turn_id: &str) -> Option<Arc<Mutex<BudgetPool>>> {
        self.parent_pool(parent_turn_id)
    }

    /// The state of the whole tree, for a UI: one row per child, no transcripts.
    pub fn tree(&self, parent_turn_id: &str) -> serde_json::Value {
        // The rows are read under the lock; everything else is built **outside** it, because
        // `ledger()` and `child_cap()` take the same lock. A turn this process does not hold
        // (never spawned here, or reclaimed after its terminal) is answered from the durable
        // record instead of as an empty row set — see `children_source` below. Returning a
        // reply from inside the guard deadlocked the connection that asked.
        let in_process = {
            let parents = self.parents.lock().expect("task state");
            parents.contains_key(parent_turn_id)
        };
        let children: Vec<serde_json::Value> = {
            let parents = self.parents.lock().expect("task state");
            parents
                .get(parent_turn_id)
                .map(|state| {
                    state
                        .children
                        .values()
                        .map(|slot| {
                            let child = &slot.state;
                            serde_json::json!({
                                "taskId": child.task_id,
                                "parentTurnId": child.parent_turn_id,
                                "childSessionId": child.child_session_id,
                                "workspaceMode": child.workspace_mode.as_str(),
                                "phase": child.phase.as_str(),
                                // The durable detach authorization (F3B C1). A reader that
                                // sees a live child under a finished turn needs this bit to
                                // tell background work from an orphan nobody will collect.
                                "detached": slot.detached,
                                "reservedRequests": child.reserved_requests,
                                // F2 §13.1: the execution-time snapshot, from the row written
                                // at spawn. Every field is present; `null` means nobody
                                // recorded it (an old row, or a spawn without a role) and is
                                // never filled in from the current role directory.
                                "role": slot.identity.role_view(),
                                "identity": slot.identity.identity_view(),
                                // The step this child last reported, and when. This is the F0
                                // task line: a projection that shows only a phase cannot say
                                // what the child is doing, and one that guesses it from the
                                // parent's tool prose is reading a summary, not a fact.
                                "lastProgress": match &slot.progress_note {
                                    Some(note) => serde_json::json!({
                                        "note": note,
                                        "atMs": slot.progress_at_ms,
                                        "spentByChild": slot.progress_total,
                                    }),
                                    None => serde_json::Value::Null,
                                },
                                // The two bounds as resolved, plus how much of the tool one is
                                // gone: "running" without them cannot tell a stuck child from a
                                // busy one. `0` is stated apart from "unlimited" so a reader
                                // never mistakes an absent total for an instant deadline, and a
                                // live row always knows its bounds.
                                "timeLimitsKnown": true,
                                "wallClockMs": child.wall_clock_ms,
                                "wallClockUnlimited": child.wall_clock_ms == 0,
                                "toolTimeMs": child.tool_time_ms,
                                "toolTimeUnlimited": child.tool_time_ms == 0,
                                "toolTimeSpentMs": slot.limits.tool.spent_ms(),
                                "toolTimeExhausted": slot.limits.tool.tripped(),
                                "result": child.result.as_ref().map(|result| result.to_view()),
                            })
                        })
                        .collect()
                })
                .unwrap_or_default()
        };
        // F2 Task 1 fix: a turn this process does not hold has no live children — but the
        // durable record does. Answering an empty list there said "this turn had no children",
        // which the store contradicts, and the page that draws the tree would drop a whole
        // run's work after a restart. The rows are projected by the same function `task.read`
        // uses (`stored::durable_children`), and ownership is the RPC port's check (it compares
        // the caller's session/branch with the turn's own record before asking here).
        let (children, source, read_failure) = if in_process {
            (children, "live", None)
        } else {
            match crate::tasks::stored::durable_children_for(self, parent_turn_id) {
                Ok(rows) => (rows, "durable", None),
                // A record that could not be read is not an empty list: the answer says so, and
                // `children` stays empty instead of carrying an object that is not a child.
                Err(reason) => (Vec::new(), "durable", Some(reason)),
            }
        };
        let ledger = self.projected_ledger(parent_turn_id);
        let limit = ledger.as_ref().and_then(|ledger| ledger.limit);
        let work_limit = ledger.as_ref().and_then(|ledger| ledger.work_request_limit);
        let available = ledger.as_ref().and_then(SpendLedger::available);
        let mode = ledger.as_ref().map_or("unknown", SpendLedger::mode);
        serde_json::json!({
            "parentTurnId": parent_turn_id,
            "maxChildren": self.child_cap(),
            "workRequestLimit": work_limit,
            "poolRequestLimit": limit,
            "poolRequests": limit,
            "available": available,
            "budgetMode": mode,
            "ledger": ledger,
            // `live` = this process holds the turn; `durable` = the answer came from the
            // recorded rows (a restart). Stated so a reader never has to guess why the live
            // step fields are absent.
            "childrenSource": source,
            // The durable record could not be read. The list is empty rather than fabricating a
            // child, and the reason travels beside it.
            "readFailed": read_failure.is_some(),
            "readFailureReason": read_failure,
            "children": children,
        })
    }
}

impl TaskBudget {
    /// The request budget a spawn asks for when the caller only gave a number.
    pub fn requests_or_default(value: Option<u64>) -> TaskBudget {
        TaskBudget::requests(value.unwrap_or(4))
    }
}

impl Drop for TaskService {
    /// Gives back every liveness claim this service still holds.
    ///
    /// A child that is settled released its own claim at settlement; what can be left here is a
    /// turn state that was never reclaimed (an abrupt teardown). Dropping the claim is right in
    /// both cases: after this service is gone nothing in this process runs that child, so the
    /// next recovery pass is free to read its row as a leftover instead of skipping it for ever.
    fn drop(&mut self) {
        let Some(store) = &self.store else {
            return;
        };
        let Ok(parents) = self.parents.lock() else {
            return;
        };
        for task_id in parents
            .values()
            .flat_map(|state| state.children.keys())
            .cloned()
            .collect::<Vec<_>>()
        {
            store.task_live_release(&task_id);
        }
    }
}

/// Whether this child was ended by one of its own time limits, and which one.
fn limit_reason(cancel: &CancelToken) -> Option<&'static str> {
    if !cancel.is_cancelled() {
        return None;
    }
    match cancel.reason().as_deref() {
        Some(reason) if reason == CANCEL_REASON_DEADLINE => Some(CANCEL_REASON_DEADLINE),
        Some(reason) if reason == CANCEL_REASON_TOOL_TIME => Some(CANCEL_REASON_TOOL_TIME),
        _ => None,
    }
}

/// The spawn line's wall-clock half: the granted total, or the fact that none was stated.
fn wall_clock_note(limits: &ChildLimits) -> String {
    if limits.wall_clock_is_unlimited() {
        "no total wall clock (progress-bounded)".to_string()
    } else {
        format!("wall clock {} ms", limits.wall_clock_ms)
    }
}

/// The spawn line's tool-time half: the cumulative allowance, or the per-call idle bound.
fn tool_time_note(limits: &ChildLimits) -> String {
    if limits.tool_time_is_unlimited() {
        format!(
            "no total tool time (one call stops after {} ms without progress)",
            limits.tool_idle_ms()
        )
    } else {
        format!("tool time {} ms", limits.tool_time_ms())
    }
}

/// The sentence a parent pays for when the wall clock is what ended the child.
///
/// It states the bound, what the child was doing when it ran out (nothing, by the time the
/// service looks), and — because "failed" alone invites a retry that would hang again — that
/// nothing it wrote was merged.
fn deadline_report(wall_clock_ms: u64, survivors: &[String]) -> String {
    let mut report = format!(
        "the child's wall-clock deadline of {wall_clock_ms} ms ran out: it was stopped and its \
         result is a failure, not a success. Nothing it wrote was merged (a child's changes only \
         reach the workspace when its result is committed), and the request(s) it did spend stay \
         spent — the pool is shared with the parent."
    );
    if survivors.is_empty() {
        report
            .push_str(" Every process it registered was terminated before this line was written.");
    } else {
        report.push_str(&format!(
            " {} process(es) it registered could not prove they stopped: {} — treat their side \
             effects as unknown.",
            survivors.len(),
            survivors.join("; ")
        ));
    }
    report
}

/// The `(taskId, revision)` pairs of a plan's inputs, as the store's batch entry type.
fn merge_entries(inputs: &[TaskResult]) -> Vec<pet_store::tasks::MergeEntry> {
    inputs
        .iter()
        .map(|input| {
            pet_store::tasks::MergeEntry::new(input.task_id.clone(), input.result_revision)
        })
        .collect()
}

/// The children of a set of results, in the shape `plan_merge` takes.
fn merge_children(inputs: &[TaskResult]) -> Vec<crate::tasks::merge::ChildMergeInput> {
    inputs
        .iter()
        .map(|result| crate::tasks::merge::ChildMergeInput {
            task_id: result.task_id.clone(),
            result_ref: result.result_ref.clone(),
            base_digest: result.base_digest.clone(),
            changed: result.changed_paths.clone(),
            kind: result.kind,
            verification_state: result.verification_state,
        })
        .collect()
}
