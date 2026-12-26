//! Reconcile goal continuations a previous process left between admission and settlement.
//!
//! [`settle_pending_attempts`] is the one meaning of "a continuation was admitted but nothing
//! judged its turn"; the live runner calls the same loop at its admission gate (see
//! `run_goal_inner`), so an in-process review failure and a process that died are settled the
//! same way.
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
//! The same pass repairs the other half of a judgement that was cut in two: a goal whose
//! status was saved and whose live blocks were not withdrawn. Every judgement saves the
//! status first and then retires the blocks, so a process that died between those two writes
//! leaves a **terminal** goal whose branch still re-states it on every request. The branches
//! come from the goal's turn rows *and* from the live block events themselves: a block is
//! written before its turn row commits, so a crash in that earlier window leaves a block on a
//! branch no turn names. The withdrawal is written through the same writer a live judgement
//! uses — idempotent, so a goal that already retired its blocks costs one read and no write.
//!
//! The pass never submits a turn and never clears the stagnation window.

use std::collections::BTreeMap;

use pet_context::{LiveBlocks, LIVE_KEY_CONSTRAINTS, LIVE_KEY_GOAL};
use pet_kernel::event::{Category, EventEnvelope};
use pet_store::Store;
use serde_json::json;

use super::{fold::GoalRecord, GoalService};

/// A generous page: reconciliation must not hide this workspace's goal behind another
/// workspace's records. The `goal.list` page has its own smaller bound.
const RECONCILE_LIMIT: u32 = 10_000;

const INTERRUPTED: &str = "a previous continuation was interrupted before it settled; inspect the recorded turn and resume";
const UNFOLDED: &str =
    "a previous continuation ended without being judged; inspect the recorded turn and resume";

/// Settle every attempt of one goal that no fold has judged, using the turn rows in `store`.
///
/// The restart pass and the live runner meet the same fact from two sides, and the meaning
/// must not fork, so the loop lives here once: a reservation whose turn row never committed
/// bought nothing and is refunded; a turn row means the continuation was admitted and its
/// budget is spent, whether or not the fold ran; a terminal is a usable previous business
/// turn, a missing one is not. The landing itself is
/// [`GoalRecord::settle_unsettled_attempt`], the one place a Blocked decision is written for
/// an unjudged turn.
///
/// Returns whether the record changed.
pub(super) fn settle_pending_attempts(
    store: &Store,
    goal: &mut GoalRecord,
) -> Result<bool, String> {
    let attempts = goal.continuation_attempts.clone();
    let mut keep = Vec::with_capacity(attempts.len());
    let mut dirty = false;
    for attempt in attempts.iter() {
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
                goal.budget_spent.continuations = goal.budget_spent.continuations.saturating_sub(1);
                dirty = true;
            }
            Some(turn) => {
                let has_terminal = turn.terminal_event_id.is_some();
                goal.settle_unsettled_attempt(
                    &attempt.turn_id,
                    has_terminal,
                    if has_terminal { UNFOLDED } else { INTERRUPTED },
                );
                keep.push(attempt.clone());
                dirty = true;
            }
        }
    }
    goal.continuation_attempts = keep;
    Ok(dirty)
}

pub fn reconcile_after_restart(store: &Store, workspace_id: &str) -> Result<usize, String> {
    let service = GoalService::new(store.clone());
    let goals = service.list_for_workspace_before_hydration(workspace_id, RECONCILE_LIMIT)?;
    let mut changed = 0;
    let mut ended: Vec<GoalRecord> = Vec::new();
    for (_, raw) in goals {
        if super::runner::is_terminal(raw.status) {
            // Nothing to settle, but the blocks this goal's end was supposed to withdraw may
            // still be in the log: the withdrawal is the second write of a judgement, and a
            // crash between the two leaves the status without it.
            ended.push(raw);
            continue;
        }
        if raw.continuation_attempts.is_empty() {
            continue;
        }
        if !raw.has_unsettled_attempts() {
            continue;
        }
        // Only a record that really needs settling reaches the hydrated read here; terminal
        // and already-settled goals above never touch their evidence blobs.
        let Some((row_revision, mut goal)) = service.read(&raw.goal_id)? else {
            continue;
        };
        if super::runner::is_terminal(goal.status) {
            ended.push(goal);
            continue;
        }
        if !goal.has_unsettled_attempts() {
            continue;
        }
        if !settle_pending_attempts(store, &mut goal)? {
            continue;
        }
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
    changed += withdraw_ended_blocks(store, ended)?;
    Ok(changed)
}

/// Withdraws the blocks of goals that ended without their withdrawal landing.
///
/// A goal record names its turns, not its branches, so the branch is read from those turns'
/// rows — **and** from the live block events, because a block is written before its turn row
/// commits and a crash in that window leaves a block on a branch no turn names. A branch the
/// turns name is swept for its own goal; a branch only the blocks name is a candidate for every
/// ended goal, and [`super::runner::withdraw_blocks`] keeps that honest — it withdraws only a
/// block this goal owns, so a branch that turns out to carry another goal's block costs one read
/// and no write. Each branch is read once, and read again after a withdrawal is written: the
/// next goal on the same branch has to see the record this pass just made, not the state it
/// replaced.
fn withdraw_ended_blocks(store: &Store, goals: Vec<GoalRecord>) -> Result<usize, String> {
    let mut by_scope: BTreeMap<(String, String), Vec<GoalRecord>> = BTreeMap::new();
    for goal in &goals {
        for scope in recorded_scopes(store, goal)? {
            by_scope.entry(scope).or_default().push(goal.clone());
        }
    }
    // Branches that currently state a goal or acceptance block but that no turn row of theirs
    // names — the block is the only handle on them. Every ended goal is a candidate here; the
    // ownership check in the withdrawal is what keeps a branch from retiring a block it does
    // not own.
    for scope in live_block_scopes(store)? {
        let entry = by_scope.entry(scope).or_default();
        for goal in &goals {
            if !entry.iter().any(|present| present.goal_id == goal.goal_id) {
                entry.push(goal.clone());
            }
        }
    }
    let mut withdrew = 0;
    for ((session_id, branch_id), goals) in by_scope {
        let mut snapshot = super::runner::branch_snapshot(store, &session_id, &branch_id)?;
        let Some(mut target) = snapshot.identity.clone() else {
            continue;
        };
        for goal in goals {
            if !super::runner::withdraw_blocks(store, &snapshot.blocks, &target, &goal)? {
                continue;
            }
            withdrew += 1;
            let _ = store.audit(
                "goal_blocks_withdrawn",
                json!({
                    "goalId": goal.goal_id,
                    "status": goal.status,
                    "sessionId": session_id,
                    "branchId": branch_id,
                }),
            );
            snapshot = super::runner::branch_snapshot(store, &session_id, &branch_id)?;
            target = snapshot.identity.clone().unwrap_or(target);
        }
    }
    Ok(withdrew)
}

/// The (session, branch) pairs this goal's recorded turns ran on.
///
/// `consumedTurns`, the continuation reservations and `lastTurnId` are the only places a goal
/// names its own turns. They are not the only place it names a branch: a block is written
/// before its turn row commits, so a goal can own a block on a branch no turn of its names.
/// This set is therefore "the branches its turns ran on", never "the branches it wrote a block
/// on" — an empty answer means no turn row, not no block (see [`live_block_scopes`]).
fn recorded_scopes(store: &Store, goal: &GoalRecord) -> Result<Vec<(String, String)>, String> {
    let mut turn_ids: Vec<&str> = goal.consumed_turns.iter().map(String::as_str).collect();
    turn_ids.extend(
        goal.continuation_attempts
            .iter()
            .map(|attempt| attempt.turn_id.as_str()),
    );
    if let Some(last) = goal.last_turn_id.as_deref() {
        turn_ids.push(last);
    }
    let mut scopes: Vec<(String, String)> = Vec::new();
    for turn_id in turn_ids {
        let Some(turn) = store.turn(turn_id).map_err(|error| error.to_string())? else {
            continue;
        };
        let scope = (turn.session_id, turn.branch_id);
        if !scopes.contains(&scope) {
            scopes.push(scope);
        }
    }
    Ok(scopes)
}

/// The (session, branch) branches that currently render a goal or acceptance block.
///
/// A block is written before its turn row commits, so a crash in that window leaves a terminal
/// goal's block on a branch none of its turns name. The block event itself carries the
/// (session, branch) it was written under — that is the branch fact, not a guess about where
/// the goal would have run — so the branches are read from the block records. Only a branch
/// whose newest record for the key is still live is returned: a branch that already retired its
/// block states nothing and needs no sweep. Plan blocks state a different fact and are left to
/// their own lifecycle, so they are not branches a terminal goal's withdrawal should visit.
fn live_block_scopes(store: &Store) -> Result<Vec<(String, String)>, String> {
    let events = store
        .read_events_of_category(Category::LiveContextBlock)
        .map_err(|error| error.to_string())?;
    let mut by_scope: BTreeMap<(String, String), Vec<EventEnvelope>> = BTreeMap::new();
    for event in events {
        by_scope
            .entry((
                event.identity.session_id.clone(),
                event.identity.branch_id.clone(),
            ))
            .or_default()
            .push(event);
    }
    let mut scopes = Vec::new();
    for (scope, events) in by_scope {
        let blocks = LiveBlocks::from_events(&events);
        if blocks
            .active()
            .iter()
            .any(|block| block.key == LIVE_KEY_GOAL || block.key == LIVE_KEY_CONSTRAINTS)
        {
            scopes.push(scope);
        }
    }
    Ok(scopes)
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

    fn legacy_goal(
        id: &str,
        workspace: &str,
        status: super::super::GoalStatus,
        blob_digest: &str,
    ) -> super::GoalRecord {
        use super::super::{AcceptanceSpec, Evidence, GoalBudget, Independence};
        let acceptance: AcceptanceSpec = serde_json::from_value(json!({
            "mode": "all",
            "criteria": [{
                "id": "check:output",
                "statement": "the output passes the independent check",
                "required": true,
                "kind": "check",
                "evidence": {
                    "command": ["checker"],
                    "cwd": ".",
                    "timeoutMs": 1000,
                    "maxOutputBytes": 4096,
                    "expectedExit": 0
                },
                "independence": "machine"
            }]
        }))
        .unwrap();
        let mut goal = GoalRecord::create(
            id,
            "deliver output",
            workspace,
            "config:test",
            acceptance,
            GoalBudget::default(),
            true,
        )
        .unwrap();
        goal.status = status;
        goal.evidence = vec![Evidence {
            criterion_id: "check:output".into(),
            goal_revision: 1,
            workspace_digest: "workspace".into(),
            attempt: 1,
            evidence_ref: blob_digest.to_string(),
            independence: Independence::Machine,
            passed: true,
            proof_source: None,
        }];
        goal
    }

    #[test]
    fn reconcile_and_repeated_list_skip_evidence_reads_for_terminal_and_no_settlement_goals() {
        use super::super::{GoalService, GoalStatus};
        use pet_store::{Store, StoreOptions};
        let root = std::env::temp_dir().join(format!(
            "goal-recovery-reads-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        std::fs::create_dir_all(&root).unwrap();
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:recovery",
            "instance:recovery",
            1,
        ))
        .unwrap();
        let service = GoalService::new(store.clone());
        let v5_blob = store
            .put_blob(
                br#"{"independence":"separate_process","passed":true,"result":{"schemaVersion":"g1-verification-v1","verdict":"verified","verifier":{"kind":"process_probe","verifierId":"pet-harness/process-verifier","independence":"separate_process","implementationVersion":"5"}}}"#,
            )
            .unwrap();
        for index in 0..2 {
            let goal = legacy_goal(
                &format!("goal:done-{index}"),
                "workspace:recovery",
                GoalStatus::Completed,
                &v5_blob.digest,
            );
            service
                .save(goal, None, &format!("mutation:done-{index}"))
                .unwrap();
        }
        store.reset_read_counts();
        let first = service
            .list_for_workspace("workspace:recovery", 100)
            .unwrap();
        assert_eq!(first.len(), 2);
        assert_eq!(
            store.read_counts().blob_reads,
            0,
            "completed goals do not recompute coverage; list must not hydrate their evidence"
        );
        store.reset_read_counts();
        let second = service
            .list_for_workspace("workspace:recovery", 100)
            .unwrap();
        assert_eq!(second.len(), 2);
        assert_eq!(
            store.read_counts().blob_reads,
            0,
            "a repeated list must not repeat blob reads for terminal goals"
        );

        let paused = legacy_goal(
            "goal:paused",
            "workspace:recovery",
            GoalStatus::Paused,
            &v5_blob.digest,
        );
        service.save(paused, None, "mutation:paused").unwrap();
        store.reset_read_counts();
        let changed = reconcile_after_restart(&store, "workspace:recovery").unwrap();
        assert_eq!(changed, 0);
        assert_eq!(
            store.read_counts().blob_reads,
            0,
            "recovery excludes terminal and no-settlement goals before hydration"
        );
        store.reset_read_counts();
        reconcile_after_restart(&store, "workspace:recovery").unwrap();
        assert_eq!(
            store.read_counts().blob_reads,
            0,
            "a repeated recovery must not read evidence blobs either"
        );
        let _ = std::fs::remove_dir_all(root);
    }
}
