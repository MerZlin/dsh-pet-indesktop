//! D6: restricted parent–child subtask parallelism.
//!
//! Design: `docs/design/FEIYU-T0-AGENT-DESIGN.md` §9.2-a (the ruling) and §16.3 (the construction
//! plan). One sentence of scope, because the whole shape follows from it: **a child is an
//! independent turn** — its own session, cancel scope and budget reservation — **not a second
//! loop**, and the parent merges its result serially. Team, orphan task pools, re-delegation and a
//! marketplace are not part of this and are not made possible by it.
//!
//! * [`model`] — the vocabulary: ids, requests, results, events, and the workspace facts.
//! * [`budget`] — one pool for the parent and every child.
//! * [`fold`] — the child state machine, folded from events; dedupe by
//!   `(parentTurnId, taskId, resultRevision)`.
//! * [`merge`] — the five merge cases **and** the eight judgments that decide whether a frozen
//!   plan may still land (path containment, pre-image and source digests, plan ownership,
//!   rollback); a conflict never overwrites.
//! * [`service`] — spawn/list/read/cancel, the merge orchestration (when a plan is frozen, when
//!   the judgments run, how a refusal reaches the caller), the parallel limit, the one-level
//!   depth, the cancellation sequence and restart reconciliation.
//! * [`stored`] — the durable answer for a child this process no longer holds (§16.7): the
//!   parent identity is checked and the newest complete result revision is read.
//! * [`runner`] — the real child turn, with a provider that spends the shared budget.
//! * [`bridge`] — the `pet-tools` port implementation the turn's tool table uses.

pub mod bridge;
pub mod budget;
pub mod fold;
pub mod merge;
pub mod model;
pub mod roles;
pub mod runner;
pub mod service;
pub mod stored;
mod usage;

pub use bridge::{TaskControlBridge, TaskWiring};
pub use budget::{BudgetError, BudgetPool, RequestBound, SpendLedger};
pub use fold::{fold, AuditKind, AuditRow, ParentPhase, TaskFold};
pub use merge::{
    apply_merge, plan_merge, Candidate, ChildMergeInput, Conflict, ConflictKind, MergeApplied,
    MergeOutcome, MergePlan, ParentChanges,
};
pub use model::{
    child_workspace, diff_snapshots, file_shas, snapshot_tree, tree_digest, tree_digest_from_files,
    ArtifactRef, BatchItemOutcome, BatchItemRequest, BatchOutcome, BatchRequest, ChangedPath,
    ChildBrief, ChildIdentity, ChildLimits, ChildPhase, ChildState, ResultKind, SpawnRequest,
    TaskBudget, TaskEvent, TaskEventKind, TaskId, TaskIdentity, TaskOrigin, TaskResult,
    ToolCallRecord, ToolClock, VerificationState, WorkspaceMode, CANCEL_REASON_DEADLINE,
    CANCEL_REASON_TOOL_TIME, DEFAULT_CHILD_TOOL_IDLE_SECONDS, DEFAULT_PARALLEL_CHILDREN,
    MAX_DELEGATION_DEPTH, MAX_PARALLEL_CHILDREN, MAX_RECORDED_TOOL_CALLS, MIN_CHILD_TOOL_SECONDS,
    MIN_CHILD_WALL_CLOCK_MS, MIN_PARALLEL_CHILDREN,
};
pub use roles::{
    auto_role_for, builtin_role, role_section, template_for_kind, RoleTemplate, DISPATCHABLE_ROLES,
};
pub use runner::{
    child_loop_config, child_system_section, child_tool_table, child_tool_table_for,
    evaluator_table, read_only_table, reviewer_table, with_tool_clock, TaskRunnerParts,
    TurnChildPlan, TurnChildRunner, READ_ONLY_WITHHELD, REVIEWER_TOOL_ALLOWLIST,
};
pub use service::{
    ChildCancelOutcome, ChildPlan, ChildRunContext, ChildRunOutcome, ChildRunner, ChildSpawnFacts,
    EndTurnReport, ParentFinish, ParentFinishReport, ParentScope, ProcessRegistry,
    QuiescenceReport, RegisteredProcess, RestartReport, ResumeReceipt, SpawnReceipt, TaskConfig,
    TaskError, TaskService, SUBTASK_CANCEL_DRAIN,
};
pub use stored::{durable_child, DurableParent};
