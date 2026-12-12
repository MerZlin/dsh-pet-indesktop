//! Reconcile goal continuations a previous process left between admission and settlement.
//!
//! Admission now commits the goal revision and the turn row together (see
//! `GoalService::save_with_turn_start`), so a fresh store cannot contain a reservation with
//! no turn. A store written before that fix — or a process that died after the commit and
//! before `GoalTurn::finish` — still can. This pass turns those rows into a durable,
//! readable fact instead of leaving `budgetSpent.continuations` ahead of `consumedTurns`
//! forever:
//!
//! * no turn row → the reservation never bought a turn; refund it and drop the attempt;
//! * turn row with a terminal → count the attempt as settled and block an active goal with
//!   a visible reason (the fold never judged it, so no evidence may be invented);
//! * turn row without a terminal → the turn was started and its outcome is unknown; count
//!   the budget as spent, keep the attempt, but do not make it the goal's `lastTurnId` and
//!   block an active goal until a person resumes it.
//!
//! The pass never submits a turn and never clears the stagnation window.

use pet_store::Store;
use serde_json::json;

use super::{GoalService, GoalStatus};

/// A generous page: reconciliation must not hide this workspace's goal behind another
/// workspace's records. The `goal.list` page has its own smaller bound.
const RECONCILE_LIMIT: u32 = 10_000;

const INTERRUPTED: &str =
    "a previous continuation was interrupted before it settled; inspect the recorded turn and resume";
const UNFOLDED: &str =
    "a previous continuation ended without being judged; inspect the recorded turn and resume";

pub fn reconcile_after_restart(store: &Store, workspace_id: &str) -> Result<usize, String> {
    let service = GoalService::new(store.clone());
    let goals = service.list_for_workspace(workspace_id, RECONCILE_LIMIT)?;
    let mut changed = 0;
    for (row_revision, mut goal) in goals {
        if matches!(goal.status, GoalStatus::Completed | GoalStatus::Cancelled)
            || goal.continuation_attempts.is_empty()
        {
            continue;
        }
        if !goal.has_unsettled_attempts() {
            continue;
        }
        let mut keep = Vec::with_capacity(goal.continuation_attempts.len());
        let mut dirty = false;
        for attempt in goal.continuation_attempts.iter() {
            if goal.consumed_turns.contains(&attempt.turn_id) {
                keep.push(attempt.clone());
                continue;
            }
            match store
                .turn(&attempt.turn_id)
                .map_err(|error| error.to_string())?
            {
                None => {
                    // Reserved, but the turn row never committed. No turn was bought.
                    goal.budget_spent.continuations =
                        goal.budget_spent.continuations.saturating_sub(1);
                    dirty = true;
                }
                Some(turn) => {
                    // The turn row exists, so the continuation was admitted. Its budget is
                    // spent whether or not the fold ran.
                    goal.consumed_turns.push(attempt.turn_id.clone());
                    if turn.terminal_event_id.is_some() {
                        // A terminal exists but `finish` did not fold it. A real turn is a
                        // usable previous business turn; the judged evidence is not.
                        if goal.last_turn_id.is_none() {
                            goal.last_turn_id = Some(attempt.turn_id.clone());
                        }
                        if goal.status == GoalStatus::Active {
                            goal.status = GoalStatus::Blocked;
                            goal.last_decision = super::GoalDecision::Blocked;
                            goal.next_action = UNFOLDED.into();
                        }
                    } else if goal.status == GoalStatus::Active {
                        // No terminal: the outcome is unknown. Do not point `lastTurnId` at
                        // it (a later continuation would demand a terminal that never came).
                        goal.status = GoalStatus::Blocked;
                        goal.last_decision = super::GoalDecision::Blocked;
                        goal.next_action = INTERRUPTED.into();
                    }
                    keep.push(attempt.clone());
                    dirty = true;
                }
            }
        }
        goal.continuation_attempts = keep;
        if dirty {
            let mutation = format!("goal-reconcile:{}:{}", goal.goal_id, row_revision);
            let audit = json!({
                "goalId": goal.goal_id,
                "status": goal.status,
                "spent": goal.budget_spent.continuations,
                "consumed": goal.consumed_turns.len(),
                "attempts": goal.continuation_attempts.len(),
            });
            service.save(goal, Some(row_revision), &mutation)?;
            let _ = store.audit("goal_attempt_reconciled", audit);
            changed += 1;
        }
    }
    Ok(changed)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn constants_are_visible_to_the_report() {
        // A compile-level guard that the reasons travel with the code, not the product.
        assert!(INTERRUPTED.contains("resume"));
        assert!(UNFOLDED.contains("resume"));
    }
}
