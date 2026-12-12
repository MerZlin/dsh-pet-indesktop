use std::collections::{BTreeMap, BTreeSet};

use pet_kernel::event::{Category, TerminalState};
use pet_kernel::Identity;
use pet_loop::TurnReport;
use pet_store::Store;
use serde_json::Value;

use super::runner::{goal_facts_digest, nobody_answered};
use super::{GoalStatus, TurnObservation};
use crate::Harness;

pub(super) struct ReviewRequest {
    pub(super) criterion_revision: u64,
    pub(super) count_turn: bool,
}

pub(super) fn requests(
    store: &Store,
    identity: &Identity,
    report: &TurnReport,
) -> Result<BTreeMap<String, u64>, String> {
    let mut requests = BTreeMap::new();
    if !report.execution_quiescent
        || report.side_effect_unknown
        || !matches!(
            report.terminal_state,
            TerminalState::Completed | TerminalState::DeliveredUnverified
        )
    {
        return Ok(requests);
    }
    let events = |category| {
        store
            .read_published_turn_events(identity, &report.turn_id, category)
            .map_err(|error| error.to_string())
    };
    let calls = events(Category::ToolCall)?;
    let operations: BTreeSet<_> = calls
        .iter()
        .filter(|call| call.payload["toolName"] == "goal.update")
        .filter_map(|call| call.payload["operationId"].as_str())
        .collect();
    if operations.is_empty() {
        return Ok(requests);
    }
    for event in events(Category::ToolResult)? {
        if event.payload["outcome"] != "succeeded"
            || !event.payload["operationId"]
                .as_str()
                .is_some_and(|id| operations.contains(id))
        {
            continue;
        }
        let Some(reference) = event.payload["outputRef"]["digest"].as_str() else {
            continue;
        };
        let bytes = store
            .get_blob(reference)
            .map_err(|error| error.to_string())?;
        let value: Value = serde_json::from_slice(&bytes).map_err(|error| error.to_string())?;
        if value["reviewRequested"] == true {
            if let (Some(id), Some(revision)) = (
                value["goalId"].as_str(),
                value["criterionRevision"].as_u64(),
            ) {
                requests.insert(id.into(), revision);
            }
        }
    }
    Ok(requests)
}

pub(crate) async fn finish_parent(
    harness: &Harness,
    identity: &Identity,
    report: &TurnReport,
) -> Result<(), String> {
    let store = harness.store();
    let service = harness.goal_service();
    for (id, criterion_revision) in requests(store, identity, report)? {
        let _claim = harness.inner.goal_claims.take(&id)?;
        let (_, goal) = service.read(&id)?.ok_or("unknown goal")?;
        if goal.status != GoalStatus::Active
            || goal.revision != criterion_revision
            || goal.has_unsettled_attempts()
        {
            continue;
        }
        let workspace = &harness.config().workspace;
        let digest = service.workspace_state(workspace)?.digest;
        let observation = TurnObservation {
            turn_id: report.turn_id.clone(),
            attempt: goal.consumed_turns.len() as u64 + 1,
            workspace_digest: digest.clone(),
            action_digest: pet_kernel::canonical::sha256_digest(report.answer.as_bytes()),
            artifact_digest: digest.clone(),
            new_facts_digest: goal_facts_digest(store, identity, &report.answer, &digest),
            work_requests: 0,
            active_ms: 0,
            waiting_user: nobody_answered(store, identity, &report.turn_id) > 0,
            blocked: false,
            model_done: false,
            evidence: vec![],
        };
        service
            .judge_observation(
                &id,
                observation,
                workspace,
                identity,
                Some(&digest),
                Some(BTreeMap::new()),
                Some(ReviewRequest {
                    criterion_revision,
                    count_turn: false,
                }),
            )
            .await?;
    }
    Ok(())
}
