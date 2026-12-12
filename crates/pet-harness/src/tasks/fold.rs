//! The child state machine, folded from events — and the only owner of it (§16.3 "fold").
//!
//! Three rules, and they are the ones that make a fan-out safe to reason about:
//!
//! 1. **One consumption per `(parentTurnId, taskId, resultRevision)`.** A duplicate or a late
//!    re-delivery is recorded as an audit row and changes nothing else: no second merge, no
//!    second charge.
//! 2. **A result that arrives after the parent's own terminal is audited, never merged.** The
//!    parent has already delivered; a child finishing afterwards must not rewrite that.
//! 3. **The fold never decides a turn's terminal.** That stays with `pet-loop`. This module
//!    reports what the children did; it does not get a vote on whether the turn is done.
//!
//! The budget in the fold is a projection of the same `units` the pool charges, so a fan-out
//! that spent more than the pool allowed shows up as an [`AuditKind::Overspent`] row instead of
//! being invisible.

use std::collections::{BTreeMap, BTreeSet};

use crate::tasks::budget::SpendLedger;
use crate::tasks::model::{
    ChildPhase, ChildState, ResultKind, TaskEvent, TaskEventKind, TaskId, TaskResult,
    VerificationState,
};

/// Whether the parent turn has published its terminal. The fold needs this fact and only this
/// fact from the loop; it is passed in rather than read, so the fold stays a pure function.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ParentPhase {
    Running,
    Terminal,
}

/// A fact worth keeping that is not a state transition.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum AuditKind {
    /// The same `(parentTurnId, taskId, resultRevision)` was delivered twice.
    DuplicateResult,
    /// The result arrived after the parent's terminal: audited, not merged.
    ArrivedAfterParentTerminal,
    /// The children's own accounting says more was spent than the pool allowed.
    Overspent,
    /// An event named a task the fold has no spawn for.
    UnknownTask,
    /// A cancellation was requested for a child that had already settled.
    CancelOfSettledChild,
}

impl AuditKind {
    pub fn as_str(self) -> &'static str {
        match self {
            AuditKind::DuplicateResult => "duplicate_result",
            AuditKind::ArrivedAfterParentTerminal => "arrived_after_parent_terminal",
            AuditKind::Overspent => "overspent",
            AuditKind::UnknownTask => "unknown_task",
            AuditKind::CancelOfSettledChild => "cancel_of_settled_child",
        }
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct AuditRow {
    pub kind: AuditKind,
    pub task_id: TaskId,
    pub parent_turn_id: String,
    pub result_revision: u64,
    pub note: String,
}

/// The fold's result.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct TaskFold {
    children: BTreeMap<TaskId, ChildState>,
    consumed: BTreeSet<(String, TaskId, u64)>,
    ledger: SpendLedger,
    merge_queue: Vec<TaskId>,
    audits: Vec<AuditRow>,
    /// Results that arrived after the parent's terminal. Kept so a UI can show them as
    /// "finished later, not included", which is a different fact from "never happened".
    late_results: Vec<(TaskId, u64)>,
    /// `(taskId, resultRevision)` the parent **merged**, in the order the merge events carry.
    ///
    /// F0 always recorded a merge as an event; F3B C3 makes that history survive a reclaimed
    /// parent state by deriving the same event from the durable claim, and this is the field
    /// that proves both paths project the same thing. Duplicates are dropped: one result is one
    /// merge, however many times its event is read.
    merged: Vec<(TaskId, u64)>,
}

impl TaskFold {
    pub fn children(&self) -> &BTreeMap<TaskId, ChildState> {
        &self.children
    }

    pub fn consumed(&self) -> &BTreeSet<(String, TaskId, u64)> {
        &self.consumed
    }

    pub fn ledger(&self) -> &SpendLedger {
        &self.ledger
    }

    /// The children whose results are waiting for the parent to merge, ordered by
    /// `(resultRevision, taskId)` so the parent consumes them in one predictable order.
    pub fn merge_queue(&self) -> &[TaskId] {
        &self.merge_queue
    }

    pub fn audits(&self) -> &[AuditRow] {
        &self.audits
    }

    pub fn late_results(&self) -> &[(TaskId, u64)] {
        &self.late_results
    }

    /// The `(taskId, resultRevision)` pairs the parent merged, in event order.
    pub fn merged(&self) -> &[(TaskId, u64)] {
        &self.merged
    }

    pub fn child(&self, task_id: &str) -> Option<&ChildState> {
        self.children.get(task_id)
    }

    pub fn settled(&self) -> usize {
        self.children
            .values()
            .filter(|child| child.phase.is_terminal())
            .count()
    }

    pub fn running(&self) -> usize {
        self.children
            .values()
            .filter(|child| !child.phase.is_terminal())
            .count()
    }

    pub fn results(&self) -> Vec<&TaskResult> {
        self.children
            .values()
            .filter_map(|child| child.result.as_ref())
            .collect()
    }

    /// The verification state a **parent** may claim from what its children said.
    ///
    /// Always `Unverified`, and that is the rule rather than an oversight: a child's verifier
    /// speaks for the child's own deliverable. The parent's turn counts as verified only when
    /// the parent's own verifier says so (§16.3 反例: "把一个 child 的 verifier 结论当成父任务
    /// acceptance 的证据"). Keeping the function here means no caller can "just read the
    /// child's state" by accident — the promotion has to be written explicitly, and there is
    /// no such code path.
    pub fn parent_verification_state(&self) -> VerificationState {
        VerificationState::Unverified
    }
}

/// Folds one parent turn's task events.
pub fn fold(events: &[TaskEvent], parent: ParentPhase, limit: impl Into<Option<u64>>) -> TaskFold {
    let limit = limit.into();
    let mut out = TaskFold {
        ledger: SpendLedger {
            limit,
            ..SpendLedger::default()
        },
        ..TaskFold::default()
    };
    // The revision that settled each child, so a later revision is a new result and an equal
    // one is a duplicate.
    let mut settled_revision: BTreeMap<TaskId, u64> = BTreeMap::new();

    for event in events {
        match event.kind {
            TaskEventKind::Spawned => {
                out.ledger
                    .reserved_by_child
                    .insert(event.task_id.clone(), event.units);
                out.children
                    .entry(event.task_id.clone())
                    .or_insert_with(|| ChildState {
                        task_id: event.task_id.clone(),
                        parent_turn_id: event.parent_turn_id.clone(),
                        // A folded spawn line does not carry the parent's session: the service
                        // records it when it spawns (that is where the cancel identity is
                        // checked), and an empty string here is "this line did not say".
                        parent_session_id: String::new(),
                        child_session_id: event.child_session_id.clone(),
                        workspace_mode: crate::tasks::model::WorkspaceMode::ReadOnly,
                        phase: ChildPhase::Spawned,
                        reserved_requests: event.units,
                        // A spawn event carries no time bound: `0` here means "this line did not
                        // state one" — unknown, not "unlimited". The service, which resolved the
                        // numbers, records them on its own `ChildState`.
                        wall_clock_ms: 0,
                        tool_time_ms: 0,
                        result: None,
                    });
            }
            TaskEventKind::Progress => {
                let Some(child) = out.children.get_mut(&event.task_id) else {
                    out.audits.push(audit(
                        AuditKind::UnknownTask,
                        event,
                        "progress for a task with no spawn record",
                    ));
                    continue;
                };
                if child.phase == ChildPhase::Spawned {
                    child.phase = ChildPhase::Running;
                }
                let entry = out
                    .ledger
                    .spent_by_child
                    .entry(event.task_id.clone())
                    .or_insert(0);
                *entry += event.units;
                out.ledger.spent += event.units;
            }
            TaskEventKind::Cancelled => {
                out.ledger.reserved_by_child.remove(&event.task_id);
                match out.children.get(&event.task_id) {
                    None => out.audits.push(audit(
                        AuditKind::UnknownTask,
                        event,
                        "cancel for a task with no spawn record",
                    )),
                    Some(child) if child.phase.is_terminal() => {
                        out.audits.push(audit(
                            AuditKind::CancelOfSettledChild,
                            event,
                            "cancel arrived for a child that had already settled",
                        ));
                    }
                    Some(_) => {}
                }
            }
            TaskEventKind::Result => {
                let Some(child) = out.children.get_mut(&event.task_id) else {
                    out.audits.push(audit(
                        AuditKind::UnknownTask,
                        event,
                        "result for a task with no spawn record",
                    ));
                    continue;
                };
                let key = (
                    event.parent_turn_id.clone(),
                    event.task_id.clone(),
                    event.result_revision,
                );
                if out.consumed.contains(&key) {
                    out.audits.push(audit(
                        AuditKind::DuplicateResult,
                        event,
                        "this result revision was already consumed; nothing was merged twice",
                    ));
                    // The charge is still real, but a duplicate delivery must not double it:
                    // the child's own total is the number, and it is already recorded.
                    out.ledger.spent_by_child.insert(
                        event.task_id.clone(),
                        child
                            .result
                            .as_ref()
                            .map(|result| result.requests_used)
                            .unwrap_or(event.units)
                            .max(out.ledger.child_spent(&event.task_id)),
                    );
                    continue;
                }
                let previous = settled_revision.get(&event.task_id).copied().unwrap_or(0);
                if event.result_revision < previous {
                    out.audits.push(audit(
                        AuditKind::DuplicateResult,
                        event,
                        "an older revision arrived after a newer one settled this task",
                    ));
                    continue;
                }
                // The result's own total replaces the progress running total: one number per
                // child, whichever is larger, so a lost progress event cannot under-count.
                let spent = out.ledger.child_spent(&event.task_id).max(event.units);
                out.ledger
                    .spent_by_child
                    .insert(event.task_id.clone(), spent);
                out.ledger.spent = out.ledger.spent_by_child.values().sum::<u64>();
                out.ledger.reserved_by_child.remove(&event.task_id);

                let result = child.result.clone().unwrap_or_else(|| TaskResult {
                    task_id: event.task_id.clone(),
                    parent_turn_id: event.parent_turn_id.clone(),
                    child_session_id: event.child_session_id.clone(),
                    result_revision: event.result_revision,
                    kind: ResultKind::Committed,
                    summary: String::new(),
                    result_ref: String::new(),
                    artifact_refs: Vec::new(),
                    verification_state: VerificationState::Unverified,
                    base_digest: String::new(),
                    changed_paths: Vec::new(),
                    requests_used: spent,
                });
                let kind = result.kind;
                child.result = Some(TaskResult {
                    result_revision: event.result_revision,
                    requests_used: spent,
                    ..result
                });
                child.phase = if kind == ResultKind::Unknown {
                    ChildPhase::Unknown
                } else {
                    ChildPhase::Settled
                };
                settled_revision.insert(event.task_id.clone(), event.result_revision);

                if parent == ParentPhase::Terminal {
                    out.audits.push(audit(
                        AuditKind::ArrivedAfterParentTerminal,
                        event,
                        "the parent had already delivered; the result is kept, not merged",
                    ));
                    out.late_results
                        .push((event.task_id.clone(), event.result_revision));
                    continue;
                }
                out.consumed.insert(key);
                if !out.merge_queue.contains(&event.task_id) {
                    out.merge_queue.push(event.task_id.clone());
                }
            }
            TaskEventKind::Merged => {
                // A merge is the parent's own act. It is recorded so the history shows the
                // order things were applied in; it changes no child's state. One result is one
                // merge: the same pair arriving twice (an event read twice, or the durable
                // claim derived next to the in-memory event) is still one line here.
                let pair = (event.task_id.clone(), event.result_revision);
                if !out.merged.contains(&pair) {
                    out.merged.push(pair);
                }
            }
        }
    }

    // One predictable order for the parent's serial consumption.
    out.merge_queue.sort_by(|left, right| {
        let left_revision = settled_revision.get(left).copied().unwrap_or(0);
        let right_revision = settled_revision.get(right).copied().unwrap_or(0);
        left_revision.cmp(&right_revision).then(left.cmp(right))
    });

    // The overspend audit is computed, not trusted: whatever the events claim, the fold checks
    // the sum against the pool it was given.
    let committed = out.ledger.committed();
    if let Some(limit) = limit.filter(|limit| committed > *limit) {
        let note = format!("children account for {committed} request(s) against a {limit} pool");
        out.audits.push(AuditRow {
            kind: AuditKind::Overspent,
            task_id: String::new(),
            parent_turn_id: String::new(),
            result_revision: 0,
            note,
        });
    }
    out
}

fn audit(kind: AuditKind, event: &TaskEvent, note: &str) -> AuditRow {
    AuditRow {
        kind,
        task_id: event.task_id.clone(),
        parent_turn_id: event.parent_turn_id.clone(),
        result_revision: event.result_revision,
        note: note.to_string(),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn spawn(task: &str, units: u64) -> TaskEvent {
        TaskEvent::new(
            TaskEventKind::Spawned,
            task,
            "turn:parent",
            format!("session:parent::task::{task}"),
            0,
            units,
            None,
        )
    }

    fn result_event(task: &str, revision: u64, units: u64) -> TaskEvent {
        TaskEvent::new(
            TaskEventKind::Result,
            task,
            "turn:parent",
            format!("session:parent::task::{task}"),
            revision,
            units,
            None,
        )
    }

    #[test]
    fn a_duplicate_delivery_is_consumed_once() {
        let events = vec![
            spawn("task:a", 3),
            result_event("task:a", 1, 2),
            result_event("task:a", 1, 2),
        ];
        let folded = fold(&events, ParentPhase::Running, 8);
        assert_eq!(folded.consumed().len(), 1);
        assert_eq!(folded.merge_queue(), &["task:a".to_string()]);
        assert_eq!(
            folded
                .audits()
                .iter()
                .filter(|a| a.kind == AuditKind::DuplicateResult)
                .count(),
            1
        );
        assert_eq!(
            folded.ledger().spent,
            2,
            "a duplicate must not double the charge"
        );
    }

    #[test]
    fn a_result_after_the_parent_terminated_is_audited_not_merged() {
        let events = vec![spawn("task:a", 2), result_event("task:a", 1, 1)];
        let folded = fold(&events, ParentPhase::Terminal, 8);
        assert!(folded.merge_queue().is_empty());
        assert!(folded.consumed().is_empty());
        assert_eq!(folded.late_results().len(), 1);
        assert!(folded
            .audits()
            .iter()
            .any(|a| a.kind == AuditKind::ArrivedAfterParentTerminal));
    }

    #[test]
    fn the_fold_detects_children_that_spent_more_than_the_pool() {
        let events = vec![
            spawn("task:a", 4),
            spawn("task:b", 4),
            result_event("task:a", 1, 4),
            result_event("task:b", 1, 4),
        ];
        let folded = fold(&events, ParentPhase::Running, 5);
        assert!(
            folded
                .audits()
                .iter()
                .any(|a| a.kind == AuditKind::Overspent),
            "8 spent against a 5 pool has to be visible: {:?}",
            folded.audits()
        );
    }

    #[test]
    fn a_childs_verification_never_becomes_the_parents() {
        let events = vec![spawn("task:a", 2), result_event("task:a", 1, 2)];
        let folded = fold(&events, ParentPhase::Running, 8);
        assert_eq!(
            folded.parent_verification_state(),
            VerificationState::Unverified,
            "the parent's verdict is the parent's to reach"
        );
    }
}
