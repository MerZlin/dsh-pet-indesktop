//! Recovery: what a restarted harness may do about a turn it did not finish.
//!
//! Three outcomes are legal — settle honestly, await a new submission, or hand an
//! unknown side effect to a person — and "continue where it left off" is not one of
//! them. This module settles each interrupted turn from the durable journal, closes
//! only outcomes supported by read-only evidence, and seals the turn without calling
//! the model or re-running a tool.
//!
//! One closure is allowed without a person, and only one (D4.5-A1, `durability.md`
//! U3): when [`crate::evidence`] can *prove*, from a read alone, that the operation
//! left nothing behind or that the durable log already settled it, its evidence event,
//! operation projection, settlement record and terminal are committed in one transaction
//! under the machine methods. Everything the check could not prove remains
//! `unknown`, `manual_required`, owned by the next start.
//!
//! (`attestation=user_attested` is never written here. That record belongs to the
//! person who checks the outside world — `pet_loop::reconcile`, D4.5-A1.)

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use pet_kernel::canonical::payload_digest;
use pet_kernel::event::{
    Category, OperationState, Outcome, Quiescence, ReasonCode, ReconcileOwner, ResolvedState,
    TerminalState, TurnTerminalPayload, TurnUsage,
};
use pet_kernel::time::now_rfc3339_millis;
use pet_kernel::{DedupKey, Identity};
use pet_store::{NewEvent, Store, StoreError};

#[path = "recovery_operations.rs"]
mod operations;
use crate::{DisplaySink, LoopError, NullDisplay, SteeringQueue, TurnReport};
pub(crate) use operations::settle_open_operations;
use operations::{
    evidence_closure_batch, inspect_started, unclosed_operation_events, unknown_projections,
};

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct TurnSettlement {
    pub turn_id: String,
    pub terminal_state: TerminalState,
    pub reason_codes: Vec<ReasonCode>,
    pub terminal_event_id: String,
    pub started_operations: Vec<String>,
    /// Always `false`: this module has no model handle at all.
    pub model_calls: u64,
    /// Always `false`: started operations are reconciled, never re-run.
    pub tool_reruns: u64,
    pub settlement_ref: String,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RecoveryOutcome {
    pub settled: Vec<TurnSettlement>,
    pub model_calls: u64,
    pub tool_reruns: u64,
}

/// Why a turn is being settled without the loop that ran it.
///
/// The terminal this module writes is the same shape either way — a turn that never
/// reached a terminal is `failed`, and the settlement record says what is owed. What
/// changes is the **reason code**, because a reader has to be able to tell "the
/// process ended" from "the store refused the terminal write until every attempt ran
/// out". Those are different facts with different next actions, and D4.5/H0-VERIFY
/// recorded the cost of conflating them: a `database is locked` that fell through to
/// nothing left the turn open forever.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SettlementCause {
    /// The process that owned the turn is gone (startup recovery).
    Restart,
    /// The turn's own process is alive and tried to settle it; the store held the
    /// write lock past every attempt, so the settlement is being finished late.
    StoreBusy,
    ChildDeadline,
    RunnerPanicked,
    /// The connection this turn was running on ended, and the process leaves with it
    /// (`serve --stdio`).
    ///
    /// Distinct from [`SettlementCause::Restart`] because the process still owns the
    /// facts — it writes the record now, with the cause it actually saw, instead of
    /// leaving a turn with no terminal until the next start notices. What it does
    /// **not** do is stay to reconcile: it exits immediately after, so open operations
    /// are still handed to the next start, exactly as a restart would hand them over.
    Disconnected,
}

impl SettlementCause {
    fn code(self) -> ReasonCode {
        match self {
            SettlementCause::Restart => ReasonCode::new(
                "interrupted_by_restart",
                Some("the process ended before the turn reached a terminal state"),
            ),
            SettlementCause::Disconnected => ReasonCode::new(
                "interrupted_by_restart",
                Some(
                    "the connection ended while the turn was running; the harness left with it \
                     before the turn reached a terminal state",
                ),
            ),
            SettlementCause::RunnerPanicked => ReasonCode::new(
                "internal_error",
                Some("the turn runner panicked before settlement"),
            ),
            SettlementCause::ChildDeadline => ReasonCode::new(
                "budget_wall_clock",
                Some("the child service reached its hard deadline"),
            ),
            SettlementCause::StoreBusy => ReasonCode::new(
                "storage_busy",
                Some(
                    "the store held a write lock past every settlement attempt; the turn was \
                     settled as failed once the store accepted writes again",
                ),
            ),
        }
    }

    /// The same code, for the case where an operation was running when the turn ended.
    fn code_with_operation(self) -> ReasonCode {
        match self {
            SettlementCause::Restart => ReasonCode::new(
                "interrupted_by_restart",
                Some(
                    "the process ended while an operation was running; a read-only check found \
                     nothing it left behind",
                ),
            ),
            SettlementCause::Disconnected => ReasonCode::new(
                "interrupted_by_restart",
                Some(
                    "the connection ended while an operation was running; a read-only check found \
                     nothing it left behind",
                ),
            ),
            SettlementCause::RunnerPanicked | SettlementCause::ChildDeadline => self.code(),
            SettlementCause::StoreBusy => ReasonCode::new(
                "storage_busy",
                Some(
                    "the store held a write lock past every settlement attempt while an operation \
                     was running; a read-only check found nothing it left behind",
                ),
            ),
        }
    }
}

/// Seals every unterminated turn of this profile. `instance_identity` is the new
/// process's identity: the recovered records are filed under the epoch that
/// observed them, not the dead one.
pub fn recover(store: &Store, instance_identity: &Identity) -> Result<RecoveryOutcome, LoopError> {
    let turns = store.unterminated_turns()?;
    let mut settled = Vec::new();
    for turn in turns {
        if repair_durable_terminal(store, &turn, &NullDisplay)? {
            continue;
        }
        // `None`: this process has no steering queue, so the pending corrections are
        // rebuilt from the log where the terminal names them.
        if let Some(settlement) = settle_turn(
            store,
            instance_identity,
            &turn,
            SettlementCause::Restart,
            &NullDisplay,
            None,
            None,
        )? {
            settled.push(settlement);
        }
    }
    Ok(RecoveryOutcome {
        settled,
        model_calls: 0,
        tool_reruns: 0,
    })
}

/// Finishes the settlement of one turn whose own loop could not write it.
///
/// Used by the service when a turn's task ended in error while `turns.terminal_state`
/// was still `NULL`: the store was locked while the loop tried to settle, and a turn
/// that is left open is indistinguishable from a hang for every client waiting on it.
/// Retrying is safe by construction —
///
/// * a turn that is already terminal is left alone (a second terminal would be a second
///   claim about the same turn);
/// * a **published** terminal event with a missing projection is repaired instead of
///   re-emitted, which is the one way the two writes can disagree (the event and the
///   `turns` row are separate transactions);
/// * otherwise the turn is settled exactly the way a restart would settle it, so the
///   record keeps its meaning: no model call, no tool re-run, operations reconciled by
///   the same read-only evidence pass.
///
/// Returns whether **this call** wrote the terminal, and nothing broader: a turn that
/// already had one — the loop settled it after the lock was released, or that terminal
/// arrived and only its projection needs repairing — answers `Ok(false)`. That is the
/// difference the caller needs to decide whether a late settlement is worth an audit
/// row, so a repair is not reported as a settlement.
pub fn settle_after_store_busy(
    store: &Store,
    instance_identity: &Identity,
    turn_id: &str,
) -> Result<bool, LoopError> {
    settle_interrupted(
        store,
        instance_identity,
        turn_id,
        SettlementCause::StoreBusy,
    )
}

pub fn settle_interrupted(
    store: &Store,
    instance_identity: &Identity,
    turn_id: &str,
    cause: SettlementCause,
) -> Result<bool, LoopError> {
    Ok(settle_live(store, instance_identity, turn_id, cause, &NullDisplay, None)?.unwrap_or(false))
}

/// Everything one live settlement of an attempt needs.
///
/// The inputs travel together because they are one request: the turn whose attempt is
/// being settled, what the process knows about its stop, and what it may still write on
/// the turn's behalf. Passing them as one value keeps the caller from having to remember
/// an order of nine positional arguments, and every field is a fact the settlement may
/// not invent — a missing stop is `None`, not a fresh token.
pub struct LiveAttempt<'a> {
    pub store: &'a Store,
    /// The process performing the settlement. The turn's own identity is read from the
    /// turn row, so a caller cannot name another session's turn.
    pub identity: &'a Identity,
    pub turn_id: &'a str,
    pub cause: SettlementCause,
    pub display: &'a dyn DisplaySink,
    /// The queue that accepted steering, when this process still holds it.
    pub steering: Option<&'a dyn SteeringQueue>,
    /// A cancel batch the runner sealed but could not append. When present it is replayed
    /// instead of rebuilding the record, because it already carries the live facts.
    pub cancelled_batch: Option<&'a [NewEvent]>,
    /// The stop this attempt accepted: `(reason, requested_at)`.
    pub cancel: Option<&'a (String, String)>,
    /// Whether this process owns the attempt. A process that never took the claim may not
    /// write its terminal.
    pub owns_attempt: bool,
}

pub fn settle_live(
    store: &Store,
    instance_identity: &Identity,
    turn_id: &str,
    cause: SettlementCause,
    display: &dyn DisplaySink,
    steering: Option<&dyn SteeringQueue>,
) -> Result<Option<bool>, LoopError> {
    settle_live_with_usage(
        LiveAttempt {
            store,
            identity: instance_identity,
            turn_id,
            cause,
            display,
            steering,
            cancelled_batch: None,
            cancel: None,
            owns_attempt: true,
        },
        None,
    )
}

pub fn settle_live_attempt(attempt: LiveAttempt<'_>) -> Result<Option<bool>, LoopError> {
    settle_live_with_usage(attempt, None)
}

pub fn settle_child_deadline(
    store: &Store,
    identity: &Identity,
    usage: &TurnUsage,
) -> Result<(), LoopError> {
    let turn_id = identity
        .turn_id
        .as_deref()
        .ok_or_else(|| LoopError::Internal("child deadline snapshot has no turn id".into()))?;
    let Some(turn) = store.turn(turn_id)? else {
        return if usage.requests.is_empty() {
            Ok(())
        } else {
            Err(LoopError::Internal(format!(
                "child turn {turn_id} is missing with captured requests"
            )))
        };
    };
    if turn.session_id != identity.session_id || turn.branch_id != identity.branch_id {
        return Err(LoopError::Internal(format!(
            "child turn {turn_id} identity conflicts with the deadline snapshot"
        )));
    }
    let expected = serde_json::to_value(usage).expect("usage serializes");
    let check_usage = |event: &pet_kernel::event::EventEnvelope| {
        if event.payload.get("usage") == Some(&expected) {
            Ok(())
        } else {
            Err(LoopError::Internal(format!(
                "child turn {turn_id} terminal usage conflicts with the deadline snapshot"
            )))
        }
    };
    if let Some(event) = store.durable_turn_terminal(&turn.session_id, &turn.branch_id, turn_id)? {
        check_usage(&event)?;
    } else if turn.terminal_state.is_some() {
        return Err(LoopError::Internal(format!(
            "child turn {turn_id} projects a missing terminal"
        )));
    }
    let settled = settle_live_with_usage(
        LiveAttempt {
            store,
            identity,
            turn_id,
            cause: SettlementCause::ChildDeadline,
            display: &NullDisplay,
            steering: None,
            cancelled_batch: None,
            cancel: None,
            owns_attempt: true,
        },
        Some(usage.clone()),
    );
    // A final recovery audit can fail after the terminal and projection already landed.
    let projection = store.turn(turn_id)?;
    let published = store.read_turn_terminal(&turn.session_id, &turn.branch_id, Some(turn_id))?;
    if let (Some(projection), Some(event)) = (projection, published) {
        if projection.terminal_event_id.as_deref() == Some(event.event_id.as_str())
            && projection.terminal_state.as_deref() == event.payload["terminalState"].as_str()
        {
            return check_usage(&event);
        }
    }
    settled?;
    Err(LoopError::Internal(format!(
        "child turn {turn_id} terminal was not projected"
    )))
}

fn settle_live_with_usage(
    attempt: LiveAttempt<'_>,
    usage: Option<TurnUsage>,
) -> Result<Option<bool>, LoopError> {
    let LiveAttempt {
        store,
        identity: instance_identity,
        turn_id,
        cause,
        display,
        steering,
        cancelled_batch,
        cancel,
        owns_attempt,
    } = attempt;
    let Some(turn) = store.turn(turn_id)? else {
        if let Some(queue) = steering {
            flush_steering(
                store,
                &instance_identity.with_turn(turn_id),
                queue,
                display,
                true,
            )?;
        }
        return Ok(None);
    };
    if repair_durable_terminal(store, &turn, display)? || turn.terminal_state.is_some() {
        return Ok(Some(false));
    }
    if !owns_attempt {
        return Ok(None);
    }
    if let Some(batch) = cancelled_batch {
        store.append_events(batch.to_vec())?;
        repair_durable_terminal(store, &turn, display)?;
        return Ok(Some(true));
    }
    let identity = settlement_identity(instance_identity, &turn);
    // With no queue to ask — the process that held it is gone — the caller passes `None`
    // and the list is rebuilt from the log where the terminal is written.
    let deferred = match steering {
        Some(queue) => Some(flush_steering(store, &identity, queue, display, true)?.0),
        None => None,
    };
    if let Some((reason, requested_at)) = cancel {
        settle_accepted_cancel(
            store,
            &turn,
            &identity,
            display,
            reason,
            requested_at,
            deferred,
        )?;
    } else {
        settle_turn(
            store,
            instance_identity,
            &turn,
            cause,
            display,
            deferred,
            usage,
        )?;
    }
    Ok(Some(true))
}

/// Whether the process that accepted this stop could attest quiescence at all.
///
/// The mapping itself lives in one place — [`crate::runner::cancel_attribution`] — and
/// this is its crate-level answer. Callers outside `pet-loop` (the branch claim, for
/// one) must not re-derive the same table from reason strings: a reason the loop treats
/// as "the owner is gone" and a reason the claim treats as "the owner could attest"
/// would be two answers to one fact.
pub fn owner_can_attest(reason: &str) -> bool {
    crate::runner::cancel_attribution(reason).2
}

fn settle_accepted_cancel(
    store: &Store,
    turn: &pet_store::TurnRow,
    identity: &Identity,
    display: &dyn DisplaySink,
    reason: &str,
    requested_at: &str,
    deferred: Option<Vec<String>>,
) -> Result<(), LoopError> {
    use crate::runner::{cancel_attribution, OperationLedger};
    let events = store.read_all_events(&turn.session_id, &turn.branch_id)?;
    let operation_events = events
        .iter()
        .filter(|event| event.identity.turn_id == identity.turn_id);
    let mut ledger = OperationLedger::default();
    for event in operation_events {
        let Some(id) = event.identity.operation_id.as_deref() else {
            continue;
        };
        match event.category {
            Category::ToolCall => {
                let name = event.payload["toolName"]
                    .as_str()
                    .ok_or_else(|| LoopError::Internal("tool call has no name".into()))?;
                let effect = serde_json::from_value(event.payload["effectClass"].clone())
                    .map_err(|err| LoopError::Internal(err.to_string()))?;
                ledger.dispatch(id, name, effect);
            }
            Category::OperationTransition if event.payload["toState"] == "started" => {
                ledger.crossed_execute_barrier(id);
            }
            Category::ToolResult => {
                let outcome = serde_json::from_value(event.payload["outcome"].clone())
                    .map_err(|err| LoopError::Internal(err.to_string()))?;
                let pair = serde_json::from_value(event.payload["pairState"].clone())
                    .map_err(|err| LoopError::Internal(err.to_string()))?;
                let error_class = event
                    .payload
                    .get("errorClass")
                    .filter(|value| !value.is_null())
                    .map(|value| serde_json::from_value(value.clone()))
                    .transpose()
                    .map_err(|err| LoopError::Internal(err.to_string()))?;
                let digest = payload_digest(&event.payload)
                    .map_err(|err| LoopError::Internal(err.to_string()))?;
                ledger.commit(
                    id,
                    outcome,
                    pair,
                    error_class,
                    event.payload["exitCode"].as_i64(),
                    // The event does not carry the tool's own declaration; a recovered
                    // ledger therefore cannot exempt the entry from the delivery gate.
                    None,
                    Some(digest),
                    event.payload["executionQuiescent"].as_bool(),
                );
            }
            _ => {}
        }
    }
    settle_open_operations(store, identity, display)?;
    // The record below is written *after* that pass, so it has to state what the journal
    // holds now: an operation the read-only evidence closed left nothing behind, and one
    // a person closed is decided too. Building the record from the pre-closure ledger was
    // how a cancel came out saying "side effect unknown" while naming nothing to
    // reconcile. Reading the log again is what covers both the operations this pass
    // closed and ones an earlier attempt closed before its terminal write was refused —
    // the ledger alone cannot see either.
    if ledger.needs_closures() {
        let closures = reconciled_closures(
            &store.read_all_events(&turn.session_id, &turn.branch_id)?,
            &turn.turn_id,
        );
        ledger.apply_closures(&closures);
    }
    // A previous attempt may have already committed the Unknown transition.
    let unresolved: Vec<_> = store
        .operations_for_turn(&turn.turn_id)?
        .into_iter()
        .filter(|operation| operation.state == OperationState::Unknown)
        .map(|operation| operation.operation_id)
        .collect();
    let unknown = ledger.side_effect_unknown();
    let (cancel_reason, requested_by, owner_can_attest) = cancel_attribution(reason);
    // The record the recovery writes is the one the live path would have written, from
    // the same facts. `owner_destroy` still cannot attest (the process that would have
    // reported is the one that died) and stays `false`; a stop this process accepted and
    // then settled late may attest **when the ledger says nothing is open** — the runner
    // has already ended here, so the only execution left to vouch for is the operations'.
    // Writing `false` unconditionally made the record say "nobody could attest" about a
    // process that was alive and had the evidence, and the claim then held the branch for
    // a fact no client could ever reconcile (B1).
    let execution_quiescent = owner_can_attest && ledger.execution_quiescent();
    let quiescent_at = execution_quiescent.then(now_rfc3339_millis);
    let facts = ledger.facts();
    let (partial, digest) = crate::partial_results_record(store, &turn.turn_id, &facts)?;
    let code = match cancel_reason {
        "owner_destroy" => "owner_destroyed",
        "parent_cancel" => "parent_cancelled",
        "system_timeout" => "system_timeout",
        _ => "user_cancelled",
    };
    let deferred = resolve_deferred_steering(store, turn, deferred)?;
    let pending = deferred
        .into_iter()
        .map(deferred_steering_note)
        .chain(
            unresolved
                .iter()
                .map(|id| format!("{id}: reconcile required")),
        )
        .collect();
    let terminal = serde_json::to_value(TurnTerminalPayload {
        turn_id: turn.turn_id.clone(),
        terminal_state: TerminalState::Cancelled,
        reason_codes: vec![ReasonCode::new(
            code,
            Some("cancel settlement recovered after the runner ended"),
        )],
        verification_id: None,
        quiescence: Some(Quiescence {
            cancel_requested: true,
            logical_result_settled: true,
            execution_quiescent,
            side_effect_unknown: unknown,
        }),
        partial_results_ref: partial.clone(),
        budget_snapshot_ref: None,
        usage: None,
        pending_items: pending,
        finalization_attempts: Some(0),
    })
    .expect("terminal serializes");
    let resolution = json!({
        "cancelReason": cancel_reason, "requestedBy": requested_by, "requestedAt": requested_at,
        "ackAt": now_rfc3339_millis(), "quiescentAt": quiescent_at, "summaryKind": "deterministic_no_model",
        "modelCallsAfterCancel": 0, "finalizationAttemptsAfterCancel": 0,
        "toolResolutions": ledger.resolutions(), "partialResultsDigest": digest,
        "partialResultsRef": partial, "logicalResultSettled": true, "executionQuiescent": execution_quiescent,
        "sideEffectUnknown": unknown, "gracefulWindowMs": 0, "forcedTermination": false,
        "cascadedChildTurns": 0, "reconcileOwner": if owner_can_attest { "current_process" } else { "next_start" }, "partialFacts": facts,
        "quiescenceAttested": owner_can_attest,
    });
    let stem = format!(
        "event:recovery-cancel-{}",
        pet_kernel::canonical::sha256_hex(turn.turn_id.as_bytes())
    );
    store.append_events(vec![
        NewEvent::new(
            format!("{stem}-terminal"),
            Category::TurnTerminal,
            identity,
            terminal,
        ),
        NewEvent::new(
            format!("{stem}-resolution"),
            Category::CancelResolution,
            identity,
            resolution,
        ),
    ])?;
    repair_durable_terminal(store, turn, display)?;
    Ok(())
}

/// The journal's own closures for this turn, as of the events it is given.
///
/// The settlement pass writes `reconciled` transitions for what it proved, and a person
/// may have written one earlier; the terminal's pending list already follows the
/// operation rows, so the cancel record's per-operation states are taken from the same
/// fact in the log rather than from a ledger built before the pass. The log is
/// append-only and ordered, so the last statement for an operation wins.
fn reconciled_closures(
    events: &[pet_kernel::event::EventEnvelope],
    turn_id: &str,
) -> std::collections::BTreeMap<String, ResolvedState> {
    let mut closures = std::collections::BTreeMap::new();
    for event in events {
        if event.category != Category::OperationTransition
            || event.identity.turn_id.as_deref() != Some(turn_id)
            || event.payload["toState"].as_str() != Some("reconciled")
        {
            continue;
        }
        let Some(operation_id) = event.payload["operationId"].as_str() else {
            continue;
        };
        let Some(resolved) = event.payload["reconcile"]["resolvedState"].as_str() else {
            continue;
        };
        if let Ok(state) =
            serde_json::from_value::<ResolvedState>(Value::String(resolved.to_owned()))
        {
            closures.insert(operation_id.to_owned(), state);
        }
    }
    closures
}

fn repair_durable_terminal(
    store: &Store,
    turn: &pet_store::TurnRow,
    display: &dyn DisplaySink,
) -> Result<bool, LoopError> {
    let Some(event) =
        store.durable_turn_terminal(&turn.session_id, &turn.branch_id, &turn.turn_id)?
    else {
        return Ok(false);
    };
    let state = event.payload["terminalState"].as_str().ok_or_else(|| {
        LoopError::Internal(format!(
            "the terminal {} does not name its state",
            event.event_id
        ))
    })?;
    let sequence = if state == "cancelled" {
        store
            .durable_cancel_resolution(&event.identity, &turn.turn_id)?
            .map_or(event.sequence, |resolution| {
                resolution.sequence.max(event.sequence)
            })
    } else {
        event.sequence
    };
    if event.watermark.published_at.is_none() || sequence > event.sequence {
        for event in store.publish_through(&turn.session_id, &turn.branch_id, sequence)? {
            display.durable(&event);
        }
    }
    if turn.terminal_event_id.as_deref() != Some(event.event_id.as_str()) {
        store.record_turn_terminal(&turn.turn_id, state, &event.event_id)?;
    }
    Ok(true)
}

pub(crate) fn deferred_steering_note(id: String) -> String {
    format!("Steering {id} was saved in this branch for the next turn.")
}

/// The caller's list when it has one — the live queue — or the log's when it does not.
///
/// Resolved where the terminal's pending items are built, not earlier: a settlement reads
/// the log for the evidence pass first, and a log that cannot be decoded has to be reported
/// by that pass (inconclusive) before anything else touches it.
fn resolve_deferred_steering(
    store: &Store,
    turn: &pet_store::TurnRow,
    from_queue: Option<Vec<String>>,
) -> Result<Vec<String>, LoopError> {
    match from_queue {
        Some(ids) => Ok(ids),
        None => deferred_steering_from_log(store, turn),
    }
}

/// Rebuild this turn's pending steering from admissions after the last recorded answer.
///
/// No later `model_message` means there is no durable answer after the admission. A
/// request in flight when the process died can leave exactly that same record, so
/// the terminal only says the correction is saved in the branch for the next turn.
fn deferred_steering_from_log(
    store: &Store,
    turn: &pet_store::TurnRow,
) -> Result<Vec<String>, LoopError> {
    let events = store.read_all_events(&turn.session_id, &turn.branch_id)?;
    let last_answer = events
        .iter()
        .filter(|event| event.category == Category::ModelMessage)
        .map(|event| event.sequence)
        .max();
    let mut deferred: Vec<String> = Vec::new();
    for event in &events {
        if event.category != Category::UserIntent
            || event.payload["intentKind"].as_str() != Some("steering")
            || event.identity.turn_id.as_deref() != Some(turn.turn_id.as_str())
        {
            continue;
        }
        if last_answer.is_some_and(|sequence| event.sequence <= sequence) {
            continue;
        }
        let Some(id) = event.payload["submissionId"].as_str() else {
            continue;
        };
        if !deferred.iter().any(|known| known == id) {
            deferred.push(id.to_owned());
        }
    }
    Ok(deferred)
}

/// Admits the queue's steering into the branch's history and returns the submissions
/// this pass took.
///
/// With `close`, the list is what the turn saved for the next one: the entries this
/// pass admitted **and** the entries an earlier closing pass admitted. A retry of the
/// closing step finds the queue empty, and the terminal it writes is the only place
/// that can still say a correction is waiting — so the queue's own record of what it
/// took at close is what the list is built from.
pub(crate) fn flush_steering(
    store: &Store,
    identity: &Identity,
    queue: &dyn SteeringQueue,
    display: &dyn DisplaySink,
    close: bool,
) -> Result<(Vec<String>, u64), LoopError> {
    let mut admitted = Vec::new();
    let mut events_written = 0;
    for input in queue.queued(close) {
        let id = input.submission_id;
        let dedup = DedupKey::from_identity(identity, &id);
        let existing = store
            .admission(&dedup)?
            .and_then(|entry| entry.admitted_event_id);
        let sequence = if let Some(event) = existing {
            store
                .event_by_id(&event)?
                .ok_or_else(|| {
                    LoopError::Internal(format!("steering admission {event} has no intent"))
                })?
                .sequence
        } else {
            let content_ref = store.put_blob(input.text.as_bytes())?;
            let event_id = format!(
                "event:steering-{}",
                pet_kernel::canonical::sha256_hex(input.receipt.receipt_id.as_bytes())
            );
            let written = store.append_admitted_intent(NewEvent::new(
                event_id,
                Category::UserIntent,
                identity,
                json!({
                    "submissionId": id,
                    "acceptanceReceiptRef": input.receipt.receipt_id,
                    "intentKind": "steering",
                    "sourceKind": "ui",
                    "payloadDigest": input.receipt.payload_digest,
                    "canonicalizationVersion": "g1-cjson-v1",
                    "contentRef": content_ref,
                    "steeringReceipt": input.steering_receipt,
                }),
            ))?;
            written[0].sequence
        };
        let published =
            store.publish_through(&identity.session_id, &identity.branch_id, sequence)?;
        events_written += published.len() as u64;
        for event in &published {
            display.durable(event);
        }
        queue.admitted(&id);
        admitted.push(id);
    }
    if close {
        // A retry of this pass sees an empty queue: the entries it took are already
        // admitted. The queue keeps what it admitted at close, so the terminal that is
        // written after a failed closing step still names them — exactly once each.
        for id in queue.deferred_at_close() {
            if !admitted.contains(&id) {
                admitted.push(id);
            }
        }
    }
    Ok((admitted, events_written))
}

/// The work the dead turn had already committed, as the facts a terminal may name.
///
/// The loop that would have written this turn's cancel resolution died with the process,
/// and its in-memory operation ledger died with it. What survives is what that ledger was
/// built from: one durable `tool_result` row per operation that got that far. A fact is
/// the row's `outcome`, its `operationId` and the digest of its payload — recomputed here
/// from the payload the store kept verbatim, which is the same value the in-memory
/// producer states (`TurnSession::partial_results`), so a recovered turn and a cancelled
/// one are comparable rather than merely similar.
///
/// Only `succeeded` results are facts, exactly as the in-memory ledger counts only
/// `Outcome::Succeeded`: a failed call is not work that survived. That also keeps this
/// pass's own synthetic `outcome_unknown` rows (written below for every started
/// operation) out of the list by construction rather than by ordering.
///
/// Reads every durable row of the turn's branch, published or not: publication is a
/// subscriber projection, and a result row the crash interrupted before publishing is
/// still work whose side effect had already happened. Recovery runs once per open turn at
/// startup, so one pass over the branch per open turn is the whole cost.
fn committed_result_facts(
    store: &Store,
    turn: &pet_store::TurnRow,
) -> Result<Vec<String>, LoopError> {
    let succeeded = serde_json::to_value(Outcome::Succeeded)
        .map_err(|error| LoopError::Internal(error.to_string()))?;
    let events = store.read_all_events(&turn.session_id, &turn.branch_id)?;
    let mut facts = Vec::new();
    for event in &events {
        if event.category != Category::ToolResult {
            continue;
        }
        // The turn's own rows only: a branch is a sequence of turns, and work a previous
        // turn committed is not this turn's partial result.
        if event.identity.turn_id.as_deref() != Some(turn.turn_id.as_str()) {
            continue;
        }
        if event.payload.get("outcome") != Some(&succeeded) {
            continue;
        }
        let Some(operation_id) = event.payload.get("operationId").and_then(Value::as_str) else {
            continue;
        };
        let digest = payload_digest(&event.payload)
            .map_err(|error| LoopError::Internal(error.to_string()))?;
        facts.push(crate::succeeded_fact(operation_id, &digest));
    }
    Ok(crate::canonical_facts(facts))
}

fn publish_settlement(
    store: &Store,
    identity: &Identity,
    written: &[pet_kernel::event::EventEnvelope],
    display: &dyn DisplaySink,
) -> Result<(), LoopError> {
    if let Some(last) = written.last() {
        for event in
            store.publish_through(&identity.session_id, &identity.branch_id, last.sequence)?
        {
            display.durable(&event);
        }
    }
    Ok(())
}

fn settlement_identity(instance_identity: &Identity, turn: &pet_store::TurnRow) -> Identity {
    Identity {
        session_id: turn.session_id.clone(),
        branch_id: turn.branch_id.clone(),
        turn_id: Some(turn.turn_id.clone()),
        request_id: None,
        operation_id: None,
        ..instance_identity.clone()
    }
}

fn settle_turn(
    store: &Store,
    instance_identity: &Identity,
    turn: &pet_store::TurnRow,
    cause: SettlementCause,
    display: &dyn DisplaySink,
    deferred: Option<Vec<String>>,
    usage: Option<TurnUsage>,
) -> Result<Option<TurnSettlement>, LoopError> {
    {
        let identity = settlement_identity(instance_identity, turn);
        let operations = store.operations_for_turn(&turn.turn_id)?;
        let started: Vec<_> = operations
            .iter()
            .filter(|row| row.state == OperationState::Started)
            .collect();
        let (closable, mut owed) = inspect_started(store, &started)?;
        owed.extend(
            operations
                .iter()
                .filter(|operation| operation.state == OperationState::Unknown)
                .map(|operation| operation.operation_id.clone()),
        );
        // The work this turn had already committed, read after the evidence pass (which
        // is what records the audited answer when a durable row cannot be decoded at all)
        // and before anything below is written: the facts come from the dead process's own
        // result rows, and this pass's synthetic `outcome_unknown` rows must never be
        // mistaken for work.
        let committed = committed_result_facts(store, turn)?;
        let (partial_results_ref, partial_results_digest) =
            crate::partial_results_record(store, &turn.turn_id, &committed)?;

        let mut events: Vec<NewEvent> = Vec::new();
        let mut counter = 0u64;
        let mut next_id = |prefix: &str| {
            counter += 1;
            format!(
                "event:recovery-{}-{}-{}-{}",
                identity.instance_epoch,
                pet_kernel::canonical::sha256_hex(turn.turn_id.as_bytes()),
                prefix,
                counter
            )
        };

        // Both causes name a process that is leaving: a disconnect settles the turn and
        // then `serve` exits, so the reconciliation of anything still open belongs to the
        // next start, not to a process that will not exist by the time a reader asks.
        let owner = match cause {
            SettlementCause::Restart | SettlementCause::Disconnected => ReconcileOwner::NextStart,
            _ => ReconcileOwner::CurrentProcess,
        };
        events.extend(unclosed_operation_events(
            &identity, &started, &closable, owner,
        ));
        let mut projections = unknown_projections(&started);
        let (closure_events, closure_projections, audits) =
            evidence_closure_batch(&identity, &closable);
        events.extend(closure_events);
        projections.extend(closure_projections);

        // `owed` is what is still a person's decision after the read-only pass, and it
        // is the only thing that may be reported as unresolved: a machine-proved
        // `not_executed` is not a side effect anyone still has to worry about.
        let side_effect_unknown = !owed.is_empty();
        let codes = if side_effect_unknown {
            vec![ReasonCode::new(
                "side_effect_unknown_unresolved",
                Some(
                    "a started operation has no result; reconcile it by hand before re-running \
                     the task",
                ),
            )]
        } else if started.is_empty() {
            vec![cause.code()]
        } else {
            vec![cause.code_with_operation()]
        };
        let deferred = resolve_deferred_steering(store, turn, deferred)?;
        let pending: Vec<String> = owed
            .iter()
            .map(|operation_id| format!("{operation_id}: reconcile required"))
            .chain(deferred.into_iter().map(deferred_steering_note))
            .collect();

        let terminal_payload = serde_json::to_value(TurnTerminalPayload {
            turn_id: turn.turn_id.clone(),
            terminal_state: TerminalState::Failed,
            reason_codes: codes.clone(),
            verification_id: None,
            quiescence: Some(Quiescence {
                cancel_requested: false,
                logical_result_settled: true,
                // The dead process cannot attest quiescence, and this one did not
                // watch the operation stop: report unknown-stop, not stopped.
                execution_quiescent: !side_effect_unknown,
                side_effect_unknown,
            }),
            partial_results_ref,
            budget_snapshot_ref: None,
            // No `usage`: the process died, and this one did not observe the dead
            // turn's requests. Inventing an empty ledger would claim the turn spent
            // nothing, which is the "silent zero" the accounting rules forbid. A reader
            // that needs the rows gets the `model_message` records that did land.
            usage,
            pending_items: pending,
            finalization_attempts: Some(0),
        })
        .expect("payload serializes");
        let settlement_record = json!({
            "turnId": turn.turn_id,
            "settlement": "settle_terminal_only",
            "modelCallsOnRecovery": 0,
            "toolRerunsOnRecovery": 0,
            "newSubmissionRequired": true,
            // What is owed, stated where a reader looks for it: whatever the read-only
            // pass could not prove is `unknown` and needs a person, not a retry.
            "reconcileState": if side_effect_unknown {
                "manual_required"
            } else if closable.is_empty() {
                "none"
            } else {
                "machine_reconciled"
            },
            "reconcileOwner": match (side_effect_unknown, cause) {
                (false, _) => "none",
                (true, SettlementCause::Restart | SettlementCause::Disconnected) => "next_start",
                (true, _) => "current_process",
            },
            // What a machine closed, named separately from what a person still owes:
            // a settlement record that merged the two would be the very conflation
            // D4.5-A1 forbids.
            "machineReconciled": closable.iter().map(|(operation_id, _)| operation_id.clone()).collect::<Vec<_>>(),
            // The same number the cancel resolution states for the same fact list, so the
            // two records can be compared instead of merely resemble each other.
            "partialResultsDigest": partial_results_digest,
            "budgetCountersPreserved": true,
            "startedOperations": started.iter().map(|operation| operation.operation_id.clone()).collect::<Vec<_>>(),
            "observedAt": now_rfc3339_millis(),
        });
        let settlement_ref = store.put_blob(
            serde_json::to_string_pretty(&settlement_record)
                .unwrap_or_default()
                .as_bytes(),
        )?;
        events.push(NewEvent::new(
            next_id("settlement"),
            Category::Delivery,
            &identity,
            json!({
                "deliveryId": format!("delivery:recovery-{}", turn.turn_id.replace(':', "-")),
                "contentRef": settlement_ref,
                "contentDigest": settlement_ref.digest,
                "partial": true,
                "verificationId": null,
                "pendingItems": owed.clone(),
            }),
        ));
        events.push(NewEvent::new(
            next_id("terminal"),
            Category::TurnTerminal,
            &identity,
            terminal_payload,
        ));
        let written = store.append_audited_operation_settlement(events, projections, audits)?;
        let terminal_event = written
            .last()
            .ok_or_else(|| LoopError::Internal("recovery wrote no terminal event".into()))?;
        let published = store.publish_through(
            &identity.session_id,
            &identity.branch_id,
            terminal_event.sequence,
        )?;
        let recorded =
            store.record_turn_terminal(&turn.turn_id, "failed", &terminal_event.event_id);
        for event in published {
            display.durable(&event);
        }
        recorded?;
        store.audit(
            "turn_settled",
            json!({
                "turnId": turn.turn_id,
                "terminalEventId": terminal_event.event_id,
                "startedOperations": started.len(),
                "machineReconciled": closable.len(),
                "owedToPerson": owed.len(),
            }),
        )?;
        Ok(Some(TurnSettlement {
            turn_id: turn.turn_id.clone(),
            terminal_state: TerminalState::Failed,
            reason_codes: codes,
            terminal_event_id: terminal_event.event_id.clone(),
            started_operations: started
                .iter()
                .map(|operation| operation.operation_id.clone())
                .collect(),
            model_calls: 0,
            tool_reruns: 0,
            settlement_ref: settlement_ref.digest,
        }))
    }
}

/// A settlement must agree with the terminal record it claims to describe.
pub fn settlement_matches_report(settlement: &TurnSettlement, report: &TurnReport) -> bool {
    settlement.terminal_event_id == report.terminal_event_id
        && settlement.terminal_state == report.terminal_state
}

/// Convenience wrapper: recovery plus the assertion that nothing was re-run.
pub fn recover_and_assert(
    store: &Store,
    identity: &Identity,
) -> Result<RecoveryOutcome, StoreError> {
    let outcome = recover(store, identity).map_err(|error| match error {
        LoopError::Store(error) => error,
        // Recovery builds no prompt, so neither arm is reachable from here; both are
        // listed because the error type says a turn can fail those ways.
        LoopError::Internal(message)
        | LoopError::ContextOverflow(message)
        | LoopError::ContextOverflowRecovery(message) => StoreError::IllegalState(message),
    })?;
    assert_eq!(outcome.model_calls, 0, "recovery must not call a model");
    assert_eq!(outcome.tool_reruns, 0, "recovery must not re-run a tool");
    Ok(outcome)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn accepted_cancel_distinguishes_tool_call_from_durable_started() {
        let root = std::env::temp_dir().join(format!("pet-recovery-gate-{}", std::process::id()));
        let store = Store::open(pet_store::StoreOptions::new(
            &root,
            "profile:test",
            "instance:test",
            1,
        ))
        .unwrap();
        let identity = Identity::new(
            "profile:test",
            "instance:test",
            1,
            "backend:test",
            "session:test",
            "branch:main",
        )
        .with_turn("turn:test");
        store
            .record_turn_start(&identity, "turn:test", None)
            .unwrap();
        let mut events = Vec::new();
        for (label, started) in [("before", false), ("after", true), ("unknown", true)] {
            let operation = format!("operation:{label}");
            let scope = identity.clone().with_operation(&operation);
            events.push(NewEvent::new(format!("event:{label}-call"), Category::ToolCall, &scope, json!({"operationId":operation,"toolName":"fs.write","toolImplementationVersion":"1","argumentsDigest":pet_kernel::canonical::sha256_digest(b"{}"),"effectClass":"write","target":{"targetKind":"file","normalizedTarget":"unchanged.txt","versionState":"absent","targetVersion":null}})));
            if started {
                events.push(NewEvent::new(
                    format!("event:{label}-started"),
                    Category::OperationTransition,
                    &scope,
                    json!({"operationId":operation,"fromState":"authorized","toState":"started"}),
                ));
            }
            let result = if label == "unknown" {
                json!({"operationId": operation, "outcome": "outcome_unknown", "pairState": "audit_only", "executionQuiescent": false})
            } else {
                json!({"operationId": operation, "outcome": "not_started", "pairState": "paired", "executionQuiescent": true, "errorClass": "cancelled"})
            };
            events.push(NewEvent::new(
                format!("event:{label}-result"),
                Category::ToolResult,
                &scope,
                result,
            ));
        }
        store.append_events(events).unwrap();
        let unknown = "operation:unknown";
        store
            .set_operation_state(&identity, unknown, OperationState::Unknown, None)
            .unwrap();
        let previous = store.operation(unknown).unwrap().unwrap();
        let cancel = ("owner_destroy".into(), "2026-01-01T00:00:00.123Z".into());
        assert_eq!(
            settle_live_attempt(LiveAttempt {
                store: &store,
                identity: &identity,
                turn_id: "turn:test",
                cause: SettlementCause::RunnerPanicked,
                display: &NullDisplay,
                steering: None,
                cancelled_batch: None,
                cancel: Some(&cancel),
                owns_attempt: true,
            })
            .unwrap(),
            Some(true)
        );
        let original = store
            .durable_cancel_resolution(&identity, "turn:test")
            .unwrap()
            .unwrap();
        let tools = &original.payload["toolResolutions"];
        let before = tools
            .as_array()
            .unwrap()
            .iter()
            .find(|r| r["operationId"] == "operation:before")
            .unwrap();
        let after = tools
            .as_array()
            .unwrap()
            .iter()
            .find(|r| r["operationId"] == "operation:after")
            .unwrap();
        assert_eq!(before["toolState"], "not_started");
        assert_eq!(after["toolState"], "started_cooperative");
        assert_eq!(original.payload["requestedAt"], cancel.1);
        assert_eq!(original.payload["sideEffectUnknown"], true);
        let terminal = store
            .durable_turn_terminal("session:test", "branch:main", "turn:test")
            .unwrap()
            .unwrap();
        assert_eq!(
            terminal.payload["pendingItems"],
            json!(["operation:unknown: reconcile required"])
        );
        assert_eq!(
            settle_live_attempt(LiveAttempt {
                store: &store,
                identity: &identity,
                turn_id: "turn:test",
                cause: SettlementCause::RunnerPanicked,
                display: &NullDisplay,
                steering: None,
                cancelled_batch: None,
                cancel: Some(&cancel),
                owns_attempt: true,
            })
            .unwrap(),
            Some(false)
        );
        let repeated = store
            .durable_cancel_resolution(&identity, "turn:test")
            .unwrap()
            .unwrap();
        assert_eq!(original.event_id, repeated.event_id);
        assert_eq!(original.payload, repeated.payload);
        let current = store.operation(unknown).unwrap().unwrap();
        assert_eq!(current.state, OperationState::Unknown);
        assert_eq!(current.updated_at, previous.updated_at);
        drop(store);
        std::fs::remove_dir_all(root).unwrap();
    }

    /// B1: a stop this process accepted and settled late may attest quiescence **when the
    /// ledger backs it** — the runner has already ended, so the only execution left to
    /// vouch for is the operations'. `owner_destroy` still cannot: the process that would
    /// have reported is the one that died.
    #[test]
    fn a_recovered_stop_attests_only_what_the_ledger_can_back() {
        let root = std::env::temp_dir().join(format!("pet-recovery-attest-{}", std::process::id()));
        let store = Store::open(pet_store::StoreOptions::new(
            &root,
            "profile:test",
            "instance:attest",
            1,
        ))
        .unwrap();
        let identity = Identity::new(
            "profile:test",
            "instance:attest",
            1,
            "backend:test",
            "session:attest",
            "branch:main",
        )
        .with_turn("turn:attest");
        store
            .record_turn_start(&identity, "turn:attest", None)
            .unwrap();
        let cancel = ("user_stop".into(), "2026-01-01T00:00:00.123Z".into());
        assert_eq!(
            settle_live_attempt(LiveAttempt {
                store: &store,
                identity: &identity,
                turn_id: "turn:attest",
                cause: SettlementCause::StoreBusy,
                display: &NullDisplay,
                steering: None,
                cancelled_batch: None,
                cancel: Some(&cancel),
                owns_attempt: true,
            })
            .unwrap(),
            Some(true)
        );
        let record = store
            .durable_cancel_resolution(&identity, "turn:attest")
            .unwrap()
            .unwrap();
        assert_eq!(
            record.payload["quiescenceAttested"], true,
            "{}",
            record.payload
        );
        assert_eq!(
            record.payload["executionQuiescent"], true,
            "{}",
            record.payload
        );
        assert!(
            record.payload["quiescentAt"].is_string(),
            "{}",
            record.payload
        );
        assert_eq!(record.payload["reconcileOwner"], "current_process");
        let terminal = store
            .durable_turn_terminal("session:attest", "branch:main", "turn:attest")
            .unwrap()
            .unwrap();
        assert_eq!(
            terminal.payload["quiescence"]["executionQuiescent"], true,
            "the terminal and the resolution state the same fact"
        );

        let owner = identity.clone().with_turn("turn:owner");
        store.record_turn_start(&owner, "turn:owner", None).unwrap();
        let cancel = ("owner_destroy".into(), "2026-01-01T00:00:00.456Z".into());
        assert_eq!(
            settle_live_attempt(LiveAttempt {
                store: &store,
                identity: &owner,
                turn_id: "turn:owner",
                cause: SettlementCause::StoreBusy,
                display: &NullDisplay,
                steering: None,
                cancelled_batch: None,
                cancel: Some(&cancel),
                owns_attempt: true,
            })
            .unwrap(),
            Some(true)
        );
        let record = store
            .durable_cancel_resolution(&owner, "turn:owner")
            .unwrap()
            .unwrap();
        assert_eq!(record.payload["quiescenceAttested"], false);
        assert_eq!(record.payload["executionQuiescent"], false);
        assert_eq!(record.payload["quiescentAt"], Value::Null);
        assert_eq!(record.payload["reconcileOwner"], "next_start");
        drop(store);
        std::fs::remove_dir_all(root).unwrap();
    }

    /// Seeds one read-only operation that crossed the execute barrier and never wrote a
    /// result: the shape a killed `fs.read` leaves in the journal.
    fn seed_started_read(store: &Store, identity: &Identity, operation: &str) {
        let target = std::env::temp_dir().join(format!(
            "pet-recovery-read-{}-{}",
            std::process::id(),
            operation.replace(':', "-")
        ));
        let _ = std::fs::remove_file(&target);
        let scope = identity.clone().with_operation(operation);
        let suffix = operation.replace(':', "-");
        store
            .append_events(vec![
                NewEvent::new(
                    format!("event:{suffix}-call"),
                    Category::ToolCall,
                    &scope,
                    json!({
                        "operationId": operation,
                        "toolName": "fs.read",
                        "toolImplementationVersion": "1",
                        "argumentsDigest": pet_kernel::canonical::sha256_digest(b"{}"),
                        "effectClass": "read",
                        "target": {
                            "targetKind": "file",
                            "normalizedTarget": target.display().to_string(),
                            "versionState": "absent",
                            "targetVersion": null,
                        },
                    }),
                ),
                NewEvent::new(
                    format!("event:{suffix}-started"),
                    Category::OperationTransition,
                    &scope,
                    json!({
                        "operationId": operation,
                        "fromState": "authorized",
                        "toState": "started",
                    }),
                ),
            ])
            .unwrap();
        store
            .set_operation_state(&scope, operation, OperationState::Started, None)
            .unwrap();
    }

    /// A1: the cancel record is written after the read-only pass, so it has to state the
    /// closure the journal holds then.
    ///
    /// Before this, a late `user_stop` over a killed read wrote
    /// `sideEffectUnknown=true` / `reconcileRequired=true` with `pendingItems=[]`: an
    /// obligation to reconcile, naming nothing a client could reconcile, and the opposite
    /// of what the same journal produces when a restart settles it. A second restart must
    /// not turn it back.
    #[test]
    fn a_late_stop_states_the_closure_the_evidence_pass_made() {
        let root = std::env::temp_dir().join(format!(
            "pet-recovery-closure-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let store = Store::open(pet_store::StoreOptions::new(
            &root,
            "profile:test",
            "instance:closure",
            1,
        ))
        .unwrap();
        let identity = Identity::new(
            "profile:test",
            "instance:closure",
            1,
            "backend:test",
            "session:closure",
            "branch:main",
        )
        .with_turn("turn:closure");
        store
            .record_turn_start(&identity, "turn:closure", None)
            .unwrap();
        seed_started_read(&store, &identity, "operation:probe");

        let cancel = ("user_stop".into(), "2026-01-01T00:00:00.123Z".into());
        assert_eq!(
            settle_live_attempt(LiveAttempt {
                store: &store,
                identity: &identity,
                turn_id: "turn:closure",
                cause: SettlementCause::StoreBusy,
                display: &NullDisplay,
                steering: None,
                cancelled_batch: None,
                cancel: Some(&cancel),
                owns_attempt: true,
            })
            .unwrap(),
            Some(true)
        );

        // The evidence pass closed the read: the journal, not the record, decided.
        let operation = store.operation("operation:probe").unwrap().unwrap();
        assert_eq!(operation.state, OperationState::Reconciled);

        let terminal = store
            .durable_turn_terminal("session:closure", "branch:main", "turn:closure")
            .unwrap()
            .unwrap();
        assert_eq!(terminal.payload["terminalState"], "cancelled");
        assert_eq!(
            terminal.payload["quiescence"]["sideEffectUnknown"], false,
            "{}",
            terminal.payload
        );
        assert_eq!(
            terminal.payload["quiescence"]["executionQuiescent"], true,
            "{}",
            terminal.payload
        );
        assert!(
            terminal
                .payload
                .get("pendingItems")
                .is_none_or(|items| { items.as_array().is_some_and(|items| items.is_empty()) }),
            "nothing is owed, so nothing is named: {}",
            terminal.payload
        );

        let record = store
            .durable_cancel_resolution(&identity, "turn:closure")
            .unwrap()
            .unwrap();
        assert_eq!(
            record.payload["sideEffectUnknown"], false,
            "{}",
            record.payload
        );
        assert_eq!(
            record.payload["executionQuiescent"], true,
            "{}",
            record.payload
        );
        assert_eq!(record.payload["quiescenceAttested"], true);
        let row = &record.payload["toolResolutions"][0];
        assert_eq!(
            row["toolState"], "started_uncooperative",
            "cell C of turn-lifecycle.md §4.2: started, never reported, no side effect"
        );
        assert_eq!(row["outcome"], "cancelled_quiescent");
        assert_eq!(row["pairState"], "paired");
        assert_eq!(row["executionQuiescent"], true);
        assert_eq!(row["sideEffectUnknown"], false);
        assert_eq!(row["reconcileRequired"], false);
        assert_eq!(row["leaseReleased"], true);

        // A restart over the same journal settles the same facts the same way.
        let restart_root = std::env::temp_dir().join(format!(
            "pet-recovery-closure-restart-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&restart_root);
        let restart = Store::open(pet_store::StoreOptions::new(
            &restart_root,
            "profile:test",
            "instance:closure-restart",
            1,
        ))
        .unwrap();
        let restart_identity = Identity::new(
            "profile:test",
            "instance:closure-restart",
            1,
            "backend:test",
            "session:closure",
            "branch:main",
        )
        .with_turn("turn:closure");
        restart
            .record_turn_start(&restart_identity, "turn:closure", None)
            .unwrap();
        seed_started_read(&restart, &restart_identity, "operation:probe");
        assert!(settle_interrupted(
            &restart,
            &restart_identity,
            "turn:closure",
            SettlementCause::Restart,
        )
        .unwrap());
        let restarted = restart
            .durable_turn_terminal("session:closure", "branch:main", "turn:closure")
            .unwrap()
            .unwrap();
        assert_eq!(restarted.payload["terminalState"], "failed");
        assert_eq!(
            restarted.payload["quiescence"]["sideEffectUnknown"], false,
            "{}",
            restarted.payload
        );
        assert_eq!(
            restarted.payload["quiescence"]["executionQuiescent"], true,
            "{}",
            restarted.payload
        );
        assert!(
            restarted
                .payload
                .get("pendingItems")
                .is_none_or(|items| { items.as_array().is_some_and(|items| items.is_empty()) }),
            "{}",
            restarted.payload
        );

        // A restart of the late-settled store writes nothing a second time.
        let before = store
            .read_all_events("session:closure", "branch:main")
            .unwrap();
        drop(store);
        let reopened = Store::open(pet_store::StoreOptions::new(
            &root,
            "profile:test",
            "instance:closure",
            2,
        ))
        .unwrap();
        let reopened_identity = Identity::new(
            "profile:test",
            "instance:closure",
            2,
            "backend:test",
            "session:closure",
            "branch:main",
        );
        let recovery = recover(&reopened, &reopened_identity).unwrap();
        assert!(
            recovery.settled.is_empty(),
            "a terminal turn is not re-settled"
        );
        let after = reopened
            .read_all_events("session:closure", "branch:main")
            .unwrap();
        assert_eq!(after.len(), before.len(), "recovery must not append");
        assert_eq!(
            after
                .iter()
                .filter(|event| event.category == Category::TurnTerminal)
                .count(),
            1
        );
        assert_eq!(
            after
                .iter()
                .filter(|event| event.category == Category::CancelResolution)
                .count(),
            1
        );

        drop(reopened);
        drop(restart);
        std::fs::remove_dir_all(root).unwrap();
        std::fs::remove_dir_all(restart_root).unwrap();
    }
}
