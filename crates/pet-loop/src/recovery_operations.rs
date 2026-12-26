use pet_kernel::event::{
    Category, OperationState, OperationTransitionPayload, Outcome, PairState, ReconcileBlock,
    ReconcileMethod, ReconcileOwner, ResolvedState, ToolResultPayload,
};
use pet_kernel::Identity;
use pet_store::{NewEvent, Store};

use crate::evidence::{self, Evidence};
use crate::{DisplaySink, LoopError};

use super::append_published;

pub(super) type EvidencePass = (Vec<(String, Evidence)>, Vec<String>);
pub(super) type EvidenceClosureBatch = (
    Vec<NewEvent>,
    Vec<(String, OperationState)>,
    Vec<(&'static str, serde_json::Value)>,
);

pub(super) fn inspect_started(
    store: &Store,
    started: &[&pet_store::OperationRow],
) -> Result<EvidencePass, LoopError> {
    let mut closable = Vec::new();
    let mut owed = Vec::new();
    for operation in started {
        let evaluation = evidence::evaluate(store, operation);
        let (kind, detail) = evaluation.audit();
        store.audit(kind, detail)?;
        match evaluation.closable_evidence() {
            Some(found) => closable.push((operation.operation_id.clone(), found.clone())),
            None => owed.push(operation.operation_id.clone()),
        }
    }
    Ok((closable, owed))
}

fn operation_event_id(identity: &Identity, operation: &str, purpose: &str) -> String {
    format!(
        "event:operation-settlement-{}-{purpose}",
        pet_kernel::canonical::sha256_hex(
            format!(
                "{}:{operation}",
                identity.turn_id.as_deref().unwrap_or_default()
            )
            .as_bytes()
        )
    )
}

pub(super) fn unclosed_operation_events(
    identity: &Identity,
    started: &[&pet_store::OperationRow],
    closable: &[(String, Evidence)],
    owner: ReconcileOwner,
) -> Vec<NewEvent> {
    let mut events = Vec::new();
    for operation in started {
        let operation_identity = identity.clone().with_operation(&operation.operation_id);
        events.push(NewEvent::new(
            operation_event_id(identity, &operation.operation_id, "unknown"),
            Category::OperationTransition,
            &operation_identity,
            serde_json::to_value(OperationTransitionPayload {
                operation_id: operation.operation_id.clone(),
                from_state: OperationState::Started,
                to_state: OperationState::Unknown,
                intent_digest: None,
                authorization_digest: None,
                authorization_ref: None,
                reconcile: Some(ReconcileBlock {
                    method: ReconcileMethod::ManualRequired,
                    resolved_state: ResolvedState::Unknown,
                    evidence_ref: Some(format!("store:operations/{}", operation.operation_id)),
                    reconcile_owner: Some(owner),
                    attestation: None,
                    note: Some("the turn ended without a settled operation; check the external state before reusing the branch".into()),
                }),
            })
            .expect("payload serializes"),
        ));
        events.push(NewEvent::new(
            operation_event_id(identity, &operation.operation_id, "result"),
            Category::ToolResult,
            &operation_identity,
            serde_json::to_value(ToolResultPayload {
                operation_id: operation.operation_id.clone(),
                outcome: Outcome::OutcomeUnknown,
                pair_state: PairState::AuditOnly,
                tool_name: None,
                target: None,
                output_ref: None,
                output_digest: None,
                summary: Some(
                    "the turn ended before the outcome was recorded; the operation was not re-run"
                        .into(),
                ),
                exit_code: None,
                error_class: None,
                truncated: None,
                media: None,
                artifacts: None,
                plan_revision: None,
                execution_quiescent: (!closable
                    .iter()
                    .any(|(id, _)| id == &operation.operation_id))
                .then_some(false),
                late_notice: None,
            })
            .expect("payload serializes"),
        ));
    }

    events
}

pub(crate) fn settle_open_operations(
    store: &Store,
    identity: &Identity,
    display: &dyn DisplaySink,
) -> Result<Vec<String>, LoopError> {
    let turn_id = identity
        .turn_id
        .as_deref()
        .ok_or_else(|| LoopError::Internal("settlement needs a turn id".into()))?;
    let operations = store.operations_for_turn(turn_id)?;
    let started: Vec<_> = operations
        .iter()
        .filter(|row| row.state == OperationState::Started)
        .collect();
    if !started.is_empty() {
        let (closable, owed) = inspect_started(store, &started)?;
        let mut events = unclosed_operation_events(
            identity,
            &started,
            &closable,
            ReconcileOwner::CurrentProcess,
        );
        let (closure_events, closure_projections, closure_audits) =
            evidence_closure_batch(identity, &closable);
        events.extend(closure_events);
        let mut projections = unknown_projections(&started);
        projections.extend(closure_projections);
        let audits = closure_audits;
        let owed = append_published(
            store,
            &identity.session_id,
            &identity.branch_id,
            display,
            move |_gate| {
                let written =
                    store.append_audited_operation_settlement(events, projections, audits)?;
                let through = written.iter().map(|event| event.sequence).max();
                Ok((owed, through))
            },
        )?;
        return Ok(owed);
    }
    Ok(Vec::new())
}

pub(super) fn evidence_closure_batch(
    identity: &Identity,
    closable: &[(String, Evidence)],
) -> EvidenceClosureBatch {
    let mut events = Vec::new();
    let mut projections = Vec::new();
    let mut audits = Vec::new();
    for (operation_id, evidence) in closable {
        let operation_identity = identity.clone().with_operation(operation_id);
        let event_id = format!(
            "event:evidence-reconcile-{}-{}",
            operation_id.replace(':', "-"),
            identity.instance_epoch
        );
        events.push(NewEvent::new(
            event_id.clone(),
            Category::OperationTransition,
            &operation_identity,
            serde_json::to_value(OperationTransitionPayload {
                operation_id: operation_id.clone(),
                from_state: OperationState::Unknown,
                to_state: OperationState::Reconciled,
                intent_digest: None,
                authorization_digest: None,
                authorization_ref: None,
                reconcile: Some(ReconcileBlock {
                    method: evidence.method,
                    resolved_state: evidence.resolved_state,
                    evidence_ref: Some(evidence.evidence_ref.clone()),
                    reconcile_owner: Some(ReconcileOwner::CurrentProcess),
                    attestation: None,
                    note: Some(evidence.detail.clone()),
                }),
            })
            .expect("payload serializes"),
        ));
        projections.push((operation_id.clone(), OperationState::Reconciled));
        audits.push((
            "operation_reconciled_by_evidence",
            serde_json::json!({
                "turnId": identity.turn_id,
                "operationId": operation_id,
                "method": evidence.method,
                "resolvedState": evidence.resolved_state,
                "reconcileOwner": ReconcileOwner::CurrentProcess,
                "evidenceRef": evidence.evidence_ref,
                "eventId": event_id,
            }),
        ));
    }
    (events, projections, audits)
}

pub(super) fn unknown_projections(
    started: &[&pet_store::OperationRow],
) -> Vec<(String, OperationState)> {
    started
        .iter()
        .map(|operation| (operation.operation_id.clone(), OperationState::Unknown))
        .collect()
}
