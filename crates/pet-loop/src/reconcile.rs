//! The one legal way to close an unknown outcome by hand (D4.5-A1).
//!
//! Recovery hands an unknown side effect to a person: the operation keeps state
//! `unknown` and the transition that produced it says `manual_required` with the
//! owner `next_start`. This module is the second half of that contract — the write
//! entry a human's confirmation goes through.
//!
//! What it will not do, by construction:
//!
//! * it never dispatches the operation again (`unknown -> started` is refused by the
//!   event gate, and this module only ever appends one transition);
//! * it never calls the model, so "reconciling" can never become "resuming";
//! * it never claims the operation succeeded: the tool result stays
//!   `outcome_unknown`/`audit_only`, the operation ends `reconciled`, and the
//!   reconcile block carries `attestation=user_attested` — a person's word, not a
//!   verification verdict;
//! * it refuses a request whose identity does not own the operation (another turn,
//!   another branch, another operation), which is what keeps an old card from
//!   unfreezing a newer turn.

use serde::{Deserialize, Serialize};

use pet_kernel::event::{
    validate_event, Attestation, Category, EventEnvelope, OperationState,
    OperationTransitionPayload, ReconcileBlock, ReconcileMethod, ReconcileOwner, ResolvedState,
};
use pet_kernel::Identity;
use pet_store::{NewEvent, Store, StoreError};

/// A human's confirmation for one unknown operation.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ReconcileRequest {
    /// Names session, branch and the turn the operation belongs to.
    pub identity: Identity,
    pub operation_id: String,
    /// What the person says the external state is. Recorded as their statement.
    pub resolved_state: ResolvedState,
    /// What they checked, in their own words.
    pub note: Option<String>,
    /// A reference they pointed at (a path, a ticket, a log line).
    pub evidence_ref: Option<String>,
    /// Must be `user`: a machine may not attest for a person.
    pub reconcile_owner: ReconcileOwner,
    pub attestation: Attestation,
}

/// What actually landed, in the terms the caller and the product need.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ReconcileOutcome {
    pub turn_id: String,
    pub operation_id: String,
    pub resolved_state: ResolvedState,
    pub reconcile_owner: ReconcileOwner,
    pub attestation: Attestation,
    pub event_id: String,
    pub sequence: u64,
    /// True when the same attestation had already been recorded (a repeated click
    /// is not a second record and not an error).
    pub already_recorded: bool,
    /// Operations of the same turn that still need a person.
    pub remaining_unknown: Vec<String>,
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum ReconcileError {
    /// The identity does not own this operation/turn (wrong turn, branch, session,
    /// unknown operation id).
    NotOwned(String),
    /// The operation exists but is not in a state a person may close.
    NotReconcilable {
        state: String,
        detail: String,
    },
    /// The operation was already closed with a different statement.
    Conflict(String),
    Store(String),
}

impl From<StoreError> for ReconcileError {
    fn from(error: StoreError) -> Self {
        ReconcileError::Store(format!("{error}"))
    }
}

fn reconcile_block(request: &ReconcileRequest) -> ReconcileBlock {
    ReconcileBlock {
        method: ReconcileMethod::ManualRequired,
        resolved_state: request.resolved_state,
        evidence_ref: request.evidence_ref.clone(),
        reconcile_owner: Some(request.reconcile_owner),
        attestation: Some(request.attestation),
        note: request.note.clone(),
    }
}

fn manual_detail(request: &ReconcileRequest) -> String {
    format!(
        "reconciled by {}: {} ({:?})",
        match request.reconcile_owner {
            ReconcileOwner::User => "user",
            ReconcileOwner::CurrentProcess => "this process",
            ReconcileOwner::NextStart => "the next start",
        },
        request
            .note
            .clone()
            .or_else(|| request.evidence_ref.clone())
            .unwrap_or_default(),
        request.resolved_state
    )
}

/// Reads one transition event back as a reconcile block, when it is one.
fn recorded_block(event: &EventEnvelope) -> Option<ReconcileBlock> {
    if event.category != Category::OperationTransition {
        return None;
    }
    if event
        .payload
        .get("toState")
        .and_then(|value| value.as_str())
        != Some("reconciled")
    {
        return None;
    }
    serde_json::from_value::<OperationTransitionPayload>(event.payload.clone())
        .ok()
        .and_then(|payload| payload.reconcile)
}

/// What a gated reconcile step decided and committed.
enum ReconcileWrite {
    Already(EventEnvelope),
    Written(EventEnvelope),
    Conflict,
    NotReconcilable { state: String, detail: String },
    NotOwned(String),
}

/// Reads the operation transitions of one turn's operation from a branch log.
fn recorded_reconcile_state<'a>(
    log: &'a [EventEnvelope],
    operation_id: &str,
    turn_id: &str,
) -> (Option<&'a EventEnvelope>, Option<String>) {
    let mut existing: Option<&EventEnvelope> = None;
    let mut last_state: Option<String> = None;
    for event in log {
        if event.category != Category::OperationTransition {
            continue;
        }
        if event
            .payload
            .get("operationId")
            .and_then(|value| value.as_str())
            != Some(operation_id)
        {
            continue;
        }
        if event.identity.turn_id.as_deref() != Some(turn_id) {
            continue;
        }
        if let Some(to_state) = event
            .payload
            .get("toState")
            .and_then(|value| value.as_str())
        {
            last_state = Some(to_state.to_string());
            if to_state == "reconciled" {
                existing = Some(event);
            }
        }
    }
    (existing, last_state)
}

/// Closes one `unknown` operation with a person's attestation.
pub fn reconcile_operation(
    store: &Store,
    request: &ReconcileRequest,
) -> Result<ReconcileOutcome, ReconcileError> {
    let Some(turn_id) = request.identity.turn_id.clone() else {
        return Err(ReconcileError::NotOwned(
            "the request must name the turn the operation belongs to (A1)".to_string(),
        ));
    };
    // 1. The turn has to exist, belong to this session/branch, and be settled: an
    //    operation of a running turn is the turn's business, not a person's.
    let Some(turn) = store.turn(&turn_id)? else {
        return Err(ReconcileError::NotOwned(format!(
            "no turn {turn_id} in this store"
        )));
    };
    if turn.session_id != request.identity.session_id
        || turn.branch_id != request.identity.branch_id
    {
        return Err(ReconcileError::NotOwned(format!(
            "turn {turn_id} belongs to {}/{}, not {}/{}",
            turn.session_id,
            turn.branch_id,
            request.identity.session_id,
            request.identity.branch_id
        )));
    }
    if turn.terminal_state.is_none() {
        return Err(ReconcileError::NotReconcilable {
            state: "running".to_string(),
            detail: format!("turn {turn_id} has not settled; its operations are still its own"),
        });
    }
    // 2. The operation has to belong to that turn. This is the "an old card may not
    //    unfreeze a newer turn" rule at the data layer.
    let Some(operation) = store.operation(&request.operation_id)? else {
        return Err(ReconcileError::NotOwned(format!(
            "no operation {} in this store",
            request.operation_id
        )));
    };
    if operation.turn_id != turn_id {
        return Err(ReconcileError::NotOwned(format!(
            "operation {} belongs to turn {}, not {turn_id}",
            request.operation_id, operation.turn_id
        )));
    }

    let operation_identity = request
        .identity
        .clone()
        .with_operation(&request.operation_id);
    let payload = serde_json::to_value(OperationTransitionPayload {
        operation_id: request.operation_id.clone(),
        from_state: OperationState::Unknown,
        to_state: OperationState::Reconciled,
        intent_digest: None,
        authorization_digest: None,
        authorization_ref: None,
        reconcile: Some(reconcile_block(request)),
    })
    .expect("payload serializes");
    let event_id = format!(
        "event:reconcile-{}-{}",
        request.operation_id.replace(':', "-"),
        request.identity.instance_epoch
    );
    let session_id = request.identity.session_id.as_str();
    let branch_id = request.identity.branch_id.as_str();

    // 3. Decide and write under the branch publication gate. Two callers may both pass the
    //    early ownership checks with "no reconcile yet" in their outside read; the one that
    //    enters the gate second must re-read the durable log and the row here, so an
    //    identical retry completes idempotently and a different attestation is a real conflict.
    let decision = store.with_branch_publish_lock(session_id, branch_id, |gate| {
        let log = store.read_all_events(session_id, branch_id)?;
        let (existing, last_state) =
            recorded_reconcile_state(&log, &request.operation_id, &turn_id);
        if let Some(event) = existing {
            let same = recorded_block(event)
                .map(|block| block == reconcile_block(request))
                .unwrap_or(false);
            if !same {
                return Ok(ReconcileWrite::Conflict);
            }
            gate.repair_operation_state(
                &request.operation_id,
                OperationState::Reconciled,
                Some(manual_detail(request)),
            )?;
            gate.publish_and_notify(session_id, branch_id, event.sequence)?;
            return Ok(ReconcileWrite::Already(event.clone()));
        }

        let Some(operation) = store.operation(&request.operation_id)? else {
            return Ok(ReconcileWrite::NotOwned(format!(
                "no operation {} in this store",
                request.operation_id
            )));
        };
        if operation.turn_id != turn_id {
            return Ok(ReconcileWrite::NotOwned(format!(
                "operation {} belongs to turn {}, not {turn_id}",
                request.operation_id, operation.turn_id
            )));
        }
        // 4. Only an `unknown` operation may be closed by hand. `started` means the
        //    turn is still working on it; `committed` never needed a person.
        if operation.state != OperationState::Unknown {
            return Ok(ReconcileWrite::NotReconcilable {
                state: pet_store::operation_state_name(operation.state).to_string(),
                detail: format!(
                    "operation {} is {}; a manual reconcile only closes an unknown outcome (A1)",
                    request.operation_id,
                    pet_store::operation_state_name(operation.state)
                ),
            });
        }
        // The durable log and the row have to agree, or we are guessing.
        if let Some(state) = last_state.as_deref() {
            if state != "unknown" {
                return Ok(ReconcileWrite::NotReconcilable {
                    state: state.to_string(),
                    detail: format!(
                        "the durable record says {} but the store row says unknown; refusing to guess which one is right",
                        state
                    ),
                });
            }
        }

        // 5. Write it through the same gate every other event goes through. The gate is
        //    what makes "only a person can close a manual_required unknown" structural. The
        //    transition event, its operation projection and its audit row commit in one
        //    transaction; publication then announces the whole published batch in log order.
        let event = NewEvent::new(
            event_id.clone(),
            Category::OperationTransition,
            &operation_identity,
            payload,
        );
        let written = gate.append_audited_operation_settlement(
            vec![event],
            vec![(request.operation_id.clone(), OperationState::Reconciled)],
            vec![(
                "operation_reconciled",
                serde_json::json!({
                    "turnId": turn_id,
                    "operationId": request.operation_id,
                    "resolvedState": request.resolved_state,
                    "attestation": request.attestation,
                    "reconcileOwner": request.reconcile_owner,
                    "eventId": event_id,
                }),
            )],
        )?;
        let written = written.last().cloned().ok_or_else(|| {
            StoreError::IllegalState("the reconcile record was not written".to_string())
        })?;
        gate.publish_and_notify(session_id, branch_id, written.sequence)?;
        Ok(ReconcileWrite::Written(written))
    })?;

    match decision {
        ReconcileWrite::Already(event) => Ok(ReconcileOutcome {
            turn_id: turn_id.clone(),
            operation_id: request.operation_id.clone(),
            resolved_state: request.resolved_state,
            reconcile_owner: request.reconcile_owner,
            attestation: request.attestation,
            event_id: event.event_id,
            sequence: event.sequence,
            already_recorded: true,
            remaining_unknown: remaining_unknown(store, &turn_id)?,
        }),
        ReconcileWrite::Written(event) => Ok(ReconcileOutcome {
            turn_id: turn_id.clone(),
            operation_id: request.operation_id.clone(),
            resolved_state: request.resolved_state,
            reconcile_owner: request.reconcile_owner,
            attestation: request.attestation,
            event_id: event.event_id,
            sequence: event.sequence,
            already_recorded: false,
            remaining_unknown: remaining_unknown(store, &turn_id)?,
        }),
        ReconcileWrite::Conflict => Err(ReconcileError::Conflict(format!(
            "operation {} was already reconciled with a different attestation",
            request.operation_id
        ))),
        ReconcileWrite::NotReconcilable { state, detail } => {
            Err(ReconcileError::NotReconcilable { state, detail })
        }
        ReconcileWrite::NotOwned(detail) => Err(ReconcileError::NotOwned(detail)),
    }
}

/// Operations of one turn that still owe a person a decision.
pub fn remaining_unknown(store: &Store, turn_id: &str) -> Result<Vec<String>, ReconcileError> {
    Ok(store
        .operations_for_turn(turn_id)?
        .into_iter()
        .filter(|row| row.state == OperationState::Unknown)
        .map(|row| row.operation_id)
        .collect())
}

/// What a machine closure landed, in the terms the caller and the product need.
#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct EvidenceReconcileOutcome {
    pub turn_id: String,
    pub operation_id: String,
    pub method: ReconcileMethod,
    pub resolved_state: ResolvedState,
    pub reconcile_owner: ReconcileOwner,
    /// Empty: a machine closure never carries an attestation. The field exists so a
    /// reader can see the emptiness rather than infer it from a missing key.
    pub attestation: Option<Attestation>,
    pub evidence_ref: String,
    pub event_id: String,
    pub sequence: u64,
    pub remaining_unknown: Vec<String>,
}

/// Closes one `unknown` operation on **machine evidence** (D4.5-A1, `durability.md`
/// U3): a read-only file-version check or a durable-settlement lookup that the caller
/// already performed through [`crate::evidence`].
///
/// This is the same landing point the human entry uses — one transition event, the
/// same write gate, the same row update — and it deliberately differs in exactly two
/// fields: `attestation` stays empty (a machine is not a witness) and
/// `reconcileOwner` is `current_process` (the process that read the target owns the
/// finding). It never dispatches the operation, never calls the model, and it refuses
/// anything that is not an `unknown` operation of the turn the identity names.
pub fn reconcile_with_evidence(
    store: &Store,
    identity: &Identity,
    operation_id: &str,
    evidence: &crate::evidence::Evidence,
) -> Result<EvidenceReconcileOutcome, ReconcileError> {
    reconcile_with_evidence_publishing(store, identity, operation_id, evidence, |_| {})
}

pub(crate) fn reconcile_with_evidence_publishing(
    store: &Store,
    identity: &Identity,
    operation_id: &str,
    evidence: &crate::evidence::Evidence,
    publish: impl Fn(&EventEnvelope),
) -> Result<EvidenceReconcileOutcome, ReconcileError> {
    let Some(turn_id) = identity.turn_id.clone() else {
        return Err(ReconcileError::NotOwned(
            "a machine closure must name the turn the operation belongs to (A1)".to_string(),
        ));
    };
    let Some(turn) = store.turn(&turn_id)? else {
        return Err(ReconcileError::NotOwned(format!(
            "no turn {turn_id} in this store"
        )));
    };
    if turn.session_id != identity.session_id || turn.branch_id != identity.branch_id {
        return Err(ReconcileError::NotOwned(format!(
            "turn {turn_id} belongs to {}/{}, not {}/{}",
            turn.session_id, turn.branch_id, identity.session_id, identity.branch_id
        )));
    }
    if evidence.evidence_ref.trim().is_empty() {
        return Err(ReconcileError::NotReconcilable {
            state: "unknown".to_string(),
            detail: "a machine closure must name the evidence it read (A1)".to_string(),
        });
    }
    let Some(operation) = store.operation(operation_id)? else {
        return Err(ReconcileError::NotOwned(format!(
            "no operation {operation_id} in this store"
        )));
    };
    if operation.turn_id != turn_id {
        return Err(ReconcileError::NotOwned(format!(
            "operation {operation_id} belongs to turn {}, not {turn_id}",
            operation.turn_id
        )));
    }

    let block = ReconcileBlock {
        method: evidence.method,
        resolved_state: evidence.resolved_state,
        evidence_ref: Some(evidence.evidence_ref.clone()),
        reconcile_owner: Some(ReconcileOwner::CurrentProcess),
        // No attestation: this is a read, not a person's word. The write gate
        // refuses an attestation on any method but `manual_required`.
        attestation: None,
        note: Some(evidence.detail.clone()),
    };
    let operation_identity = identity.clone().with_operation(operation_id);
    let payload = serde_json::to_value(OperationTransitionPayload {
        operation_id: operation_id.to_string(),
        from_state: OperationState::Unknown,
        to_state: OperationState::Reconciled,
        intent_digest: None,
        authorization_digest: None,
        authorization_ref: None,
        reconcile: Some(block.clone()),
    })
    .expect("payload serializes");
    let event_id = format!(
        "event:evidence-reconcile-{}-{}",
        operation_id.replace(':', "-"),
        identity.instance_epoch
    );
    let session_id = identity.session_id.as_str();
    let branch_id = identity.branch_id.as_str();

    let decision = store.with_branch_publish_lock(session_id, branch_id, |gate| {
        let log = store.read_all_events(session_id, branch_id)?;
        let (existing, _) = recorded_reconcile_state(&log, operation_id, &turn_id);
        if let Some(event) = existing {
            if recorded_block(event) != Some(block.clone()) {
                return Ok(ReconcileWrite::Conflict);
            }
            gate.repair_operation_state(
                operation_id,
                OperationState::Reconciled,
                Some(evidence.detail.clone()),
            )?;
            let published = gate.publish_and_notify(session_id, branch_id, event.sequence)?;
            for published_event in &published {
                publish(published_event);
            }
            return Ok(ReconcileWrite::Already(event.clone()));
        }
        let Some(operation) = store.operation(operation_id)? else {
            return Ok(ReconcileWrite::NotOwned(format!(
                "no operation {operation_id} in this store"
            )));
        };
        if operation.turn_id != turn_id {
            return Ok(ReconcileWrite::NotOwned(format!(
                "operation {operation_id} belongs to turn {}, not {turn_id}",
                operation.turn_id
            )));
        }
        if operation.state != OperationState::Unknown {
            return Ok(ReconcileWrite::NotReconcilable {
                state: pet_store::operation_state_name(operation.state).to_string(),
                detail: format!(
                    "operation {operation_id} is {}; evidence only closes an unknown outcome",
                    pet_store::operation_state_name(operation.state)
                ),
            });
        }

        // Its own audit kind: a machine finding is never filed under the human entry's
        // name, so "who closed this" stays answerable from the audit log alone. The audit row
        // commits in the same transaction as the event and projection.
        let written = gate.append_audited_operation_settlement(
            vec![NewEvent::new(
                event_id.clone(),
                Category::OperationTransition,
                &operation_identity,
                payload,
            )],
            vec![(operation_id.to_owned(), OperationState::Reconciled)],
            vec![(
                "operation_reconciled_by_evidence",
                serde_json::json!({
                    "turnId": turn_id,
                    "operationId": operation_id,
                    "method": evidence.method,
                    "resolvedState": evidence.resolved_state,
                    "reconcileOwner": ReconcileOwner::CurrentProcess,
                    "evidenceRef": evidence.evidence_ref,
                    "eventId": event_id,
                }),
            )],
        )?;
        let written = written.last().cloned().ok_or_else(|| {
            StoreError::IllegalState("the evidence reconcile record was not written".to_string())
        })?;
        let published = gate.publish_and_notify(session_id, branch_id, written.sequence)?;
        for published_event in &published {
            publish(published_event);
        }
        Ok(ReconcileWrite::Written(written))
    })?;

    match decision {
        ReconcileWrite::Already(event) | ReconcileWrite::Written(event) => {
            Ok(EvidenceReconcileOutcome {
                turn_id: turn_id.clone(),
                operation_id: operation_id.to_string(),
                method: evidence.method,
                resolved_state: evidence.resolved_state,
                reconcile_owner: ReconcileOwner::CurrentProcess,
                attestation: None,
                evidence_ref: evidence.evidence_ref.clone(),
                event_id: event.event_id,
                sequence: event.sequence,
                remaining_unknown: remaining_unknown(store, &turn_id)?,
            })
        }
        ReconcileWrite::Conflict => Err(ReconcileError::Conflict(format!(
            "operation {operation_id} was already reconciled with a different statement"
        ))),
        ReconcileWrite::NotReconcilable { state, detail } => {
            Err(ReconcileError::NotReconcilable { state, detail })
        }
        ReconcileWrite::NotOwned(detail) => Err(ReconcileError::NotOwned(detail)),
    }
}

/// Re-validates the record this module writes. Kept here so the invariant is
/// exercised where the writer lives, not only in the kernel's own tests.
pub fn validate_reconcile_event(event: &EventEnvelope) -> Result<(), String> {
    validate_event(event)
        .map_err(|error| format!("a manual reconcile record must pass the write gate: {error}"))
}
