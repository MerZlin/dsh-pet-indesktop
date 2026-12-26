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
use crate::brokers::SteeringStatus;
pub use crate::brokers::{MachineSteeringKind, SteeringOrigin};
use crate::{
    suffix, DisplaySink, LoopError, NullDisplay, SteeringInput, SteeringQueue, TurnReport,
};
pub(crate) use operations::settle_open_operations;
use operations::{
    evidence_closure_batch, inspect_started, unclosed_operation_events, unknown_projections,
};

/// The window between a recovery producer's append and its publish, while that producer
/// holds the branch's publication gate.
///
/// `publish_through` runs as a watermark, so the first writer to publish after an append makes
/// the appended row visible on someone else's behalf. A producer that lets that happen its own
/// display comes out empty. A test arms this seam to hold the window open and ask the store
/// whether another writer can reach the branch there.
pub const SETTLEMENT_AFTER_APPEND: &str = "loop.settlement.after_append";

/// The window between persisting a steering submission and offering it to the running turn's
/// in-memory queue.
pub const STEERING_AFTER_PENDING_SAVE: &str = "loop.steering.after_pending_save";

/// The window between registering a turn's steering observer and applying the observer's
/// initial pending-user snapshot.
pub const STEERING_AFTER_OBSERVER_REGISTRATION: &str = "loop.steering.after_observer_registration";

/// The window before a steering flush takes the branch publication gate.
pub const STEERING_FLUSH_BEFORE_GATE: &str = "loop.steering.flush_before_gate";

/// The window while a steering flush holds the branch publication gate.
pub const STEERING_FLUSH_AT_GATE: &str = "loop.steering.flush_at_gate";

/// The window before a late steering refusal takes the branch publication gate.
pub const STEERING_REJECT_BEFORE_GATE: &str = "loop.steering.reject_before_gate";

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

/// Captured by the outer timer before process cleanup or any storage retries.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct ChildDeadline {
    pub wall_clock_ms: u64,
    pub elapsed_ms: u64,
    pub fired_at_ms: u128,
}

/// Why a turn is being settled without the loop that ran it.
///
/// An observed child deadline is a budget stop once the evidence pass clears
/// all effects. Unresolved effects and other interruptions settle as failures.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum SettlementCause {
    /// The process that owned the turn is gone (startup recovery).
    Restart,
    /// The turn's own process is alive and tried to settle it; the store held the
    /// write lock past every attempt, so the settlement is being finished late.
    StoreBusy,
    ChildDeadline(ChildDeadline),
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
            SettlementCause::ChildDeadline(_) => ReasonCode::new(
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
            SettlementCause::RunnerPanicked | SettlementCause::ChildDeadline(_) => self.code(),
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
    // A pending steering accepted for a turn whose terminal was already repaired (or whose
    // row vanished) has no open settlement left to materialize it. Fold those rows here so
    // the accepted text is still part of the branch for the next turn.
    for record in store.all_pending_steering()? {
        let identity = Identity {
            profile_id: record.profile_id.clone(),
            backend_id: record.backend_id.clone(),
            session_id: record.session_id.clone(),
            branch_id: record.branch_id.clone(),
            turn_id: Some(record.target_turn_id.clone()),
            ..instance_identity.clone()
        };
        materialize_pending_steering(store, &identity, &NullDisplay)?;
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
    deadline: ChildDeadline,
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
            cause: SettlementCause::ChildDeadline(deadline),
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
        append_published(
            store,
            &turn.session_id,
            &turn.branch_id,
            display,
            move |gate| {
                let written = gate.append_events(batch.to_vec())?;
                let through = written.iter().map(|event| event.sequence).max();
                Ok(((), through))
            },
        )?;
        repair_durable_terminal(store, &turn, display)?;
        return Ok(Some(true));
    }
    let identity = settlement_identity(store, instance_identity, &turn)?;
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
                ledger.dispatch(id, name, effect, None);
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
    // Materialize steering accepted for this turn before any receipt convergence or
    // terminal write: a kill between accept and the first flush leaves only the pending
    // fact, and this is where the accepted text enters the branch without a client resend.
    materialize_pending_steering(store, identity, display)?;
    // Whatever the queue still held was flushed before this call, or — on a restart —
    // is rebuilt from the log below. A receipt an earlier pass left at `accepted` is
    // finished here, before the cancel record states what was pending.
    converge_steering_receipts(store, identity, turn, display)?;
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
    // Owned until the terminal and the cancel record that name the digest are committed below:
    // the facts are this pass's, so a collection that removed the bytes between the put and that
    // commit would leave both records pointing at nothing.
    let (partial_put, digest) = crate::partial_results_record_owned(store, &turn.turn_id, &facts)?;
    let partial = partial_put.as_ref().map(|put| put.reference().clone());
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
    let identity = identity.clone();
    append_published(
        store,
        &turn.session_id,
        &turn.branch_id,
        display,
        move |gate| {
            let written = gate.append_events(vec![
                NewEvent::new(
                    format!("{stem}-terminal"),
                    Category::TurnTerminal,
                    &identity,
                    terminal,
                ),
                NewEvent::new(
                    format!("{stem}-resolution"),
                    Category::CancelResolution,
                    &identity,
                    resolution,
                ),
            ])?;
            let through = written.iter().map(|event| event.sequence).max();
            Ok(((), through))
        },
    )?;
    // The terminal and the cancel record are durable, so they are the references now.
    if let Some(put) = partial_put {
        put.adopt();
    }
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
    // Publishing is asked for unconditionally, under the gate, instead of being decided from
    // the row this function read a moment ago: the read and the publish are separate steps, and
    // a producer that published this terminal in between would leave this call announcing
    // nothing. `publish_through` answers with what it actually made visible, which is empty
    // when there is nothing left — so the same call repairs an unpublished terminal and
    // announces a published-but-never-displayed one without duplicating either.
    publish_through_displayed(store, &turn.session_id, &turn.branch_id, sequence, display)?;
    if turn.terminal_event_id.as_deref() != Some(event.event_id.as_str()) {
        store.record_turn_terminal(&turn.turn_id, state, &event.event_id)?;
    }
    Ok(true)
}

pub(crate) fn deferred_steering_note(id: String) -> String {
    format!("Steering {id} was saved in this branch for the next turn.")
}

/// The stable global event id of one steering receipt transition.
///
/// The dedup key carries the full scope (profile, backend, session, branch, submission),
/// and the transition is part of the seed, so two scopes naming the same submission get
/// two distinct event ids while a retry or restart of one scope names the same id again.
pub fn steering_receipt_event_id(
    identity: &Identity,
    submission_id: &str,
    transition: &str,
) -> String {
    let dedup = DedupKey::from_identity(identity, submission_id);
    let seed = format!(
        "steering-receipt\u{1f}{}\u{1f}{transition}",
        dedup.storage_key()
    );
    format!(
        "event:steering-{transition}-{}",
        pet_kernel::canonical::sha256_hex(seed.as_bytes())
    )
}

fn steering_intent_event_id(identity: &Identity, submission_id: &str) -> String {
    let dedup = DedupKey::from_identity(identity, submission_id);
    let seed = format!("steering-intent\u{1f}{}", dedup.storage_key());
    format!(
        "event:steering-intent-{}",
        pet_kernel::canonical::sha256_hex(seed.as_bytes())
    )
}

/// Classifies a steering submission for callers outside this crate (the RPC acceptance
/// path), returning the source kind and the machine subtype when it is machine-authored.
pub fn classify_steering_source(
    submission_id: &str,
    payload: &Value,
) -> (&'static str, Option<&'static str>) {
    let origin = SteeringOrigin::classify(submission_id, Some(payload));
    (origin.source_kind(), origin.machine_subtype())
}

#[derive(Clone, Debug)]
struct SteeringSource {
    source_kind: String,
    machine_subtype: Option<String>,
}

impl SteeringSource {
    fn from_pending(record: &pet_store::PendingSteeringRecord) -> SteeringSource {
        let origin = SteeringOrigin::from_persisted(
            &record.submission_id,
            &record.source_kind,
            record.machine_subtype.as_deref(),
        );
        if origin.is_machine() {
            SteeringSource {
                source_kind: origin.source_kind().to_string(),
                machine_subtype: origin
                    .machine_subtype()
                    .map(str::to_string)
                    .or_else(|| record.machine_subtype.clone()),
            }
        } else {
            SteeringSource {
                source_kind: if record.source_kind.is_empty() {
                    "ui".to_string()
                } else {
                    record.source_kind.clone()
                },
                machine_subtype: None,
            }
        }
    }

    fn from_queue(
        queue: &dyn SteeringQueue,
        input: &SteeringInput,
        pending: Option<&pet_store::PendingSteeringRecord>,
    ) -> SteeringSource {
        if let Some(record) = pending {
            return SteeringSource::from_pending(record);
        }
        let origin = queue.steering_origin(&input.submission_id);
        let origin = if origin.is_machine() {
            origin
        } else {
            SteeringOrigin::classify(&input.submission_id, None)
        };
        if origin.is_machine() {
            SteeringSource {
                source_kind: origin.source_kind().to_string(),
                machine_subtype: origin.machine_subtype().map(str::to_string),
            }
        } else {
            SteeringSource {
                source_kind: "ui".to_string(),
                machine_subtype: None,
            }
        }
    }

    fn origin(&self, submission_id: &str) -> SteeringOrigin {
        SteeringOrigin::from_persisted(
            submission_id,
            &self.source_kind,
            self.machine_subtype.as_deref(),
        )
    }
}

fn pending_steering_input(
    store: &Store,
    record: &pet_store::PendingSteeringRecord,
) -> Result<(SteeringInput, SteeringSource), LoopError> {
    let dedup = DedupKey {
        profile_id: record.profile_id.clone(),
        backend_id: record.backend_id.clone(),
        session_id: record.session_id.clone(),
        branch_id: record.branch_id.clone(),
        submission_id: record.submission_id.clone(),
    };
    let admission = store.admission(&dedup)?.ok_or_else(|| {
        LoopError::Internal(format!(
            "pending steering {} has no acceptance record",
            record.submission_id
        ))
    })?;
    let bytes = store.get_blob(&record.content_ref.digest)?;
    let text = String::from_utf8_lossy(&bytes).into_owned();
    let receipt = admission.receipt();
    let source = SteeringSource::from_pending(record);
    let steering_receipt = crate::SteeringReceipt {
        submission_id: record.submission_id.clone(),
        accepted_at: record.accepted_at.clone(),
        target_turn_id: Some(record.target_turn_id.clone()),
        status: SteeringStatus::Accepted,
        reason: None,
    };
    Ok((
        SteeringInput {
            submission_id: record.submission_id.clone(),
            receipt,
            text,
            steering_receipt,
        },
        source,
    ))
}

/// Turns pending steering rows accepted for this turn into durable intents and terminal
/// receipts.
///
/// Consumption is read from the log, not assumed: an intent already admitted and followed
/// by a model message is `drained`; anything else belongs to the next turn and is
/// `deferred`.
fn materialize_pending_steering(
    store: &Store,
    identity: &Identity,
    display: &dyn DisplaySink,
) -> Result<(), LoopError> {
    let Some(turn_id) = identity.turn_id.as_deref() else {
        return Ok(());
    };
    let rows =
        store.pending_steering_for_turn(&identity.session_id, &identity.branch_id, turn_id)?;
    if rows.is_empty() {
        return Ok(());
    }
    let events = store.read_all_events(&identity.session_id, &identity.branch_id)?;
    let last_answer = events
        .iter()
        .filter(|event| event.category == Category::ModelMessage)
        .map(|event| event.sequence)
        .max();
    for record in rows {
        let (input, source) = pending_steering_input(store, &record)?;
        let dedup = DedupKey::from_identity(identity, &record.submission_id);
        let admitted_event = store
            .admission(&dedup)?
            .and_then(|entry| entry.admitted_event_id);
        let delivered = admitted_event
            .as_deref()
            .and_then(|event_id| events.iter().find(|event| event.event_id == event_id))
            .map(|intent| intent.sequence)
            .is_some_and(|sequence| last_answer.is_some_and(|answer| answer > sequence));
        let step = SteeringStep::prepare(
            &input,
            identity,
            !delivered,
            source.source_kind.clone(),
            source.machine_subtype.clone(),
        )?;
        let (status, _, _) = step.apply(store, identity, display)?;
        let status = SteeringStatus::parse(&status).ok_or_else(|| {
            LoopError::Internal(format!(
                "steering {} has an unknown receipt status {status:?}",
                record.submission_id
            ))
        })?;
        let resolved = match status {
            SteeringStatus::Deferred => pet_store::PENDING_STEERING_DEFERRED,
            SteeringStatus::Drained => pet_store::PENDING_STEERING_DRAINED,
            SteeringStatus::Accepted => {
                return Err(LoopError::Internal(format!(
                    "pending steering {} did not leave the accepted state",
                    record.submission_id
                )));
            }
            SteeringStatus::Undelivered => {
                return Err(LoopError::Internal(format!(
                    "pending steering {} is undelivered despite an admission",
                    record.submission_id
                )));
            }
        };
        let admitted_event = store
            .admission(&dedup)?
            .and_then(|entry| entry.admitted_event_id);
        store.resolve_pending_steering(&dedup, resolved, admitted_event.as_deref())?;
    }
    Ok(())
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
        if SteeringOrigin::classify(id, Some(&event.payload)).is_machine() {
            continue;
        }
        if !deferred.iter().any(|known| known == id) {
            deferred.push(id.to_owned());
        }
    }
    Ok(deferred)
}

/// One steering submission's durable steps, prepared before the branch gate is taken and
/// applied under it.
///
/// The payloads depend on the submission, not on what the log says, so building them first
/// keeps the gated section down to the store calls that really have to be ordered against
/// other producers.
struct SteeringStep {
    dedup: DedupKey,
    submission_id: String,
    text: String,
    intent_id: String,
    receipt_ref: String,
    payload_digest: String,
    source_kind: String,
    machine_subtype: Option<String>,
    accepted_event: NewEvent,
    state_event: NewEvent,
}

impl SteeringStep {
    fn prepare(
        input: &SteeringInput,
        identity: &Identity,
        close: bool,
        source_kind: String,
        machine_subtype: Option<String>,
    ) -> Result<SteeringStep, LoopError> {
        let mut accepted = input.steering_receipt.clone();
        accepted.status = SteeringStatus::Accepted;
        accepted.reason = None;
        let accepted_event = NewEvent::new(
            steering_receipt_event_id(identity, &input.submission_id, "accepted"),
            Category::SteeringReceipt,
            identity,
            serde_json::to_value(&accepted)
                .map_err(|error| LoopError::Internal(error.to_string()))?,
        );
        let mut state = input.steering_receipt.clone();
        state.status = if close {
            SteeringStatus::Deferred
        } else {
            SteeringStatus::Drained
        };
        state.reason = close.then(|| deferred_steering_reason().to_string());
        let state_event = NewEvent::new(
            steering_receipt_event_id(identity, &input.submission_id, state.status.as_str()),
            Category::SteeringReceipt,
            identity,
            serde_json::to_value(&state).map_err(|error| LoopError::Internal(error.to_string()))?,
        );
        Ok(SteeringStep {
            dedup: DedupKey::from_identity(identity, &input.submission_id),
            submission_id: input.submission_id.clone(),
            text: input.text.clone(),
            intent_id: steering_intent_event_id(identity, &input.submission_id),
            receipt_ref: input.receipt.receipt_id.clone(),
            payload_digest: input.receipt.payload_digest.clone(),
            source_kind,
            machine_subtype,
            accepted_event,
            state_event,
        })
    }

    /// Admission, the accepted receipt and the terminal transition, with each step's append,
    /// publish and display inside one hold of the branch capture gate.
    ///
    /// Returns the receipt status this pass leaves behind, whether this pass wrote the
    /// transition, and how many rows its publishes made visible.
    fn apply(
        &self,
        store: &Store,
        identity: &Identity,
        display: &dyn DisplaySink,
    ) -> Result<(String, bool, u64), LoopError> {
        let session_id = identity.session_id.clone();
        let branch_id = identity.branch_id.clone();
        pet_kernel::failpoint::hit(STEERING_FLUSH_BEFORE_GATE);
        let step = store.with_branch_publish_lock(&session_id, &branch_id, |gate| {
            pet_kernel::failpoint::hit(STEERING_FLUSH_AT_GATE);
            let (status, already_terminal, mut published) =
                self.admit_under_lock(store, identity, gate, &session_id, &branch_id, display)?;
            if already_terminal {
                return Ok((status, false, published));
            }
            let (record, took_it) = match store.append_steering_receipt(
                self.state_event.clone(),
                Some(crate::SteeringStatus::Accepted.as_str()),
            )? {
                pet_store::SteeringReceiptAppend::Appended(record) => (record, true),
                pet_store::SteeringReceiptAppend::Unchanged(record) => (record, false),
            };
            published += publish_locked(gate, &session_id, &branch_id, record.sequence, display)?
                .len() as u64;
            Ok((record.status, took_it, published))
        })?;
        Ok(step)
    }

    /// Writes the admission intent, the `accepted` receipt and their publish, and reports the
    /// receipt status the log now holds — **without** choosing `drained`/`deferred`.
    ///
    /// A provisional caller uses this to put the correction into the branch (so the very next
    /// request carries it) and settles its terminal state later, once it knows whether a request
    /// that carries the correction was really answered. `already_terminal` is true when another
    /// pass has already settled this submission, so the caller must not settle it again.
    fn admit_only(
        &self,
        store: &Store,
        identity: &Identity,
        display: &dyn DisplaySink,
    ) -> Result<(String, bool, u64), LoopError> {
        let session_id = identity.session_id.clone();
        let branch_id = identity.branch_id.clone();
        pet_kernel::failpoint::hit(STEERING_FLUSH_BEFORE_GATE);
        let out = store.with_branch_publish_lock(&session_id, &branch_id, |gate| {
            pet_kernel::failpoint::hit(STEERING_FLUSH_AT_GATE);
            self.admit_under_lock(store, identity, gate, &session_id, &branch_id, display)
        })?;
        Ok(out)
    }

    /// The shared admission half of [`SteeringStep::apply`]: the intent row, the `accepted`
    /// receipt and the publish that makes the pair visible. Returns
    /// `(current receipt status, already terminal, rows published)`.
    fn admit_under_lock(
        &self,
        store: &Store,
        identity: &Identity,
        gate: &pet_store::BranchPublish<'_>,
        session_id: &str,
        branch_id: &str,
        display: &dyn DisplaySink,
    ) -> Result<(String, bool, u64), pet_store::StoreError> {
        let mut published = 0u64;
        if store
            .admission(&self.dedup)?
            .and_then(|entry| entry.admitted_event_id)
            .is_none()
        {
            // The put owns the text bytes until the intent row that names them commits. The
            // admission below is the adopt point: another pass that admitted this
            // submission first wrote a row naming the same text, so the digest has a
            // reference either way.
            let content = store.put_blob_owned(self.text.as_bytes())?;
            let mut payload = json!({
                "submissionId": self.submission_id,
                "acceptanceReceiptRef": self.receipt_ref,
                "intentKind": "steering",
                "sourceKind": self.source_kind,
                "payloadDigest": self.payload_digest,
                "canonicalizationVersion": "g1-cjson-v1",
                "contentRef": content.reference().clone(),
            });
            if let Some(subtype) = &self.machine_subtype {
                payload["applicationSource"] = json!({
                    "machine": {
                        "subtype": subtype,
                        "source": "harness",
                    }
                });
            }
            let intent = NewEvent::new(
                self.intent_id.clone(),
                Category::UserIntent,
                identity,
                payload,
            );
            if let Err(error) =
                store.append_admitted_intent_with_events(intent, vec![self.accepted_event.clone()])
            {
                // A concurrent pass for the same submission may have admitted it first. Its
                // transaction wrote the intent and the accepted receipt together, so a
                // re-read that sees the admission is authoritative and this pass continues
                // from it; anything else is the real error.
                if store
                    .admission(&self.dedup)?
                    .and_then(|entry| entry.admitted_event_id)
                    .is_none()
                {
                    return Err(error);
                }
            }
            content.adopt();
        }
        // The admission names its own intent row. Publishing through that row makes the
        // pair visible whether this pass wrote it or found it, and repairs an admission a
        // crash left durable and unpublished.
        let admitted = store
            .admission(&self.dedup)?
            .and_then(|entry| entry.admitted_event_id)
            .ok_or_else(|| {
                pet_store::StoreError::IllegalState(format!(
                    "steering {} was neither admitted by this pass nor by another",
                    self.submission_id
                ))
            })?;
        let intent = gate.event_by_id(&admitted)?.ok_or_else(|| {
            pet_store::StoreError::IllegalState(format!(
                "steering admission {admitted} has no intent"
            ))
        })?;
        published +=
            publish_locked(gate, session_id, branch_id, intent.sequence, display)?.len() as u64;
        let mut current = store.steering_receipt(session_id, branch_id, &self.submission_id)?;
        if current.is_none() {
            // An admission with no receipt event: an older build embedded the receipt in
            // the intent payload, and a crash between the admission and the receipt's own
            // append leaves the same shape. Writing it here — conditionally on "none" —
            // completes the pair before the terminal transition is attempted, instead of
            // stranding the submission at an admission no receipt explains.
            current = Some(
                match store.append_steering_receipt(self.accepted_event.clone(), None)? {
                    pet_store::SteeringReceiptAppend::Appended(record) => {
                        published +=
                            publish_locked(gate, session_id, branch_id, record.sequence, display)?
                                .len() as u64;
                        record
                    }
                    pet_store::SteeringReceiptAppend::Unchanged(record) => record,
                },
            );
        }
        let current = current.expect("the receipt exists after the repair");
        let already_terminal =
            crate::SteeringStatus::parse(&current.status) != Some(crate::SteeringStatus::Accepted);
        Ok((current.status, already_terminal, published))
    }
}

/// Admits the queue's steering into the branch's history and returns the submissions
/// this pass took.
///
/// With `close`, the list is what the turn saved for the next one: the entries this
/// pass admitted **and** the entries an earlier closing pass admitted. A retry of the
/// closing step finds the queue empty, and the terminal it writes is the only place
/// that can still say a correction is waiting — so the queue's own record of what it
/// took at close is what the list is built from.
///
/// The receipt state is read from the log (one fold per submission) and the terminal
/// transition is written with `expected_prev = accepted`. A retry — or a second pass
/// racing this one — therefore answers with the receipt that exists instead of
/// appending a second one under the same event id.
pub fn flush_steering(
    store: &Store,
    identity: &Identity,
    queue: &dyn SteeringQueue,
    display: &dyn DisplaySink,
    close: bool,
) -> Result<(Vec<String>, u64), LoopError> {
    let mut admitted = Vec::new();
    let mut events_written = 0u64;
    let mut handled = std::collections::BTreeSet::new();
    // Closing stops new admissions and waits for in-flight ones first; only then does the
    // durable pending read below see every row that can still belong to this turn.
    let queued_inputs = queue.queued(close);
    let pending_rows = match identity.turn_id.as_deref() {
        Some(turn_id) => {
            store.pending_steering_for_turn(&identity.session_id, &identity.branch_id, turn_id)?
        }
        None => Vec::new(),
    };
    let mut work: Vec<(
        SteeringInput,
        Option<pet_store::PendingSteeringRecord>,
        SteeringSource,
    )> = Vec::new();
    for input in queued_inputs {
        let dedup = DedupKey::from_identity(identity, &input.submission_id);
        let pending = store.pending_steering(&dedup)?;
        let source = SteeringSource::from_queue(queue, &input, pending.as_ref());
        handled.insert(input.submission_id.clone());
        work.push((input, pending, source));
    }
    // The durable pending fact is the source of truth; an entry that never reached the
    // in-memory queue (a closed queue, or a retry after the projection was lost) is still
    // delivered from here.
    for record in pending_rows {
        if handled.contains(&record.submission_id) {
            continue;
        }
        let (input, source) = pending_steering_input(store, &record)?;
        work.push((input, Some(record), source));
    }
    for (input, pending, source) in work {
        let step = SteeringStep::prepare(
            &input,
            identity,
            close,
            source.source_kind.clone(),
            source.machine_subtype.clone(),
        )?;
        let id = step.submission_id.clone();
        let dedup = step.dedup.clone();
        let (status, took_it, published) = step.apply(store, identity, display)?;
        events_written += published;
        let status = SteeringStatus::parse(&status).ok_or_else(|| {
            LoopError::Internal(format!(
                "steering {id} has an unknown receipt status {status:?}"
            ))
        })?;
        let settled = match status {
            SteeringStatus::Accepted => {
                return Err(LoopError::Internal(format!(
                    "steering {id} did not accept its terminal transition"
                )));
            }
            observed => observed,
        };
        if pending
            .as_ref()
            .is_some_and(|record| record.state == pet_store::PENDING_STEERING_PENDING)
        {
            let resolved = match settled {
                SteeringStatus::Deferred => pet_store::PENDING_STEERING_DEFERRED,
                SteeringStatus::Drained => pet_store::PENDING_STEERING_DRAINED,
                _ => {
                    return Err(LoopError::Internal(format!(
                        "pending steering {id} stayed in an unsettled state"
                    )));
                }
            };
            let admitted_event = store
                .admission(&dedup)?
                .and_then(|entry| entry.admitted_event_id);
            store.resolve_pending_steering(&dedup, resolved, admitted_event.as_deref())?;
        }
        let origin = source.origin(&id);
        let generation = pending.as_ref().map(|record| record.generation);
        match settled {
            SteeringStatus::Deferred => {
                queue.adopt(&id, generation, origin, true);
                if origin.is_user() {
                    admitted.push(id);
                }
            }
            SteeringStatus::Drained if took_it => {
                queue.adopt(&id, generation, origin, false);
                admitted.push(id);
            }
            SteeringStatus::Drained => {
                // Already delivered in an earlier round: drop it from the queue without
                // recording it as the next turn's. A close that lost a race to that
                // drain must not name a correction the log says the model replayed.
                queue.adopt(&id, generation, origin, false);
            }
            SteeringStatus::Undelivered => {
                return Err(LoopError::Internal(format!(
                    "steering {id} is undelivered but its submission was admitted"
                )));
            }
            SteeringStatus::Accepted => unreachable!("refused above"),
        }
    }
    if close {
        // A retry of this pass sees an empty queue: the entries it took are already
        // admitted. The queue keeps what it admitted at close, so the terminal that is
        // written after a failed closing step still names them — exactly once each.
        for id in queue.deferred_at_close() {
            if !admitted.contains(&id) && queue.steering_origin(&id).is_user() {
                admitted.push(id);
            }
        }
    }
    Ok((admitted, events_written))
}

/// One steering admission held between its branch intent and its terminal receipt state.
///
/// [`flush_steering_provisional`] writes the intent and the `accepted` receipt — so the
/// correction is in the branch and the next request carries it — but leaves the durable row
/// `pending` and the receipt at `accepted`. The caller later calls
/// [`settle_provisional_steering`] with the truth of what happened: a request that carried the
/// correction was answered (`drained`), or none was sent at all (`deferred`). Until then the
/// correction is never reported as processed by the model.
pub(crate) struct ProvisionalSteering {
    dedup: DedupKey,
    submission_id: String,
    accepted_at: String,
    target_turn_id: Option<String>,
}

/// Admits the queue's steering into the branch's history **without** settling its terminal
/// receipt state.
///
/// This is the admission half of [`flush_steering`], split out for the budget wrap-up: the
/// correction must be in the branch before the wrap-up request is assembled, but whether it is
/// `drained` (a request carrying it was sent) or `deferred` (no such request left the harness)
/// is decided only after the build. Returns the submissions taken, the handles needed to settle
/// them, and how many rows its publishes made visible.
pub(crate) fn flush_steering_provisional(
    store: &Store,
    identity: &Identity,
    queue: &dyn SteeringQueue,
    display: &dyn DisplaySink,
) -> Result<(Vec<String>, Vec<ProvisionalSteering>, u64), LoopError> {
    let mut admitted = Vec::new();
    let mut settlements = Vec::new();
    let mut events_written = 0u64;
    let mut handled = std::collections::BTreeSet::new();
    let queued_inputs = queue.queued(false);
    let pending_rows = match identity.turn_id.as_deref() {
        Some(turn_id) => {
            store.pending_steering_for_turn(&identity.session_id, &identity.branch_id, turn_id)?
        }
        None => Vec::new(),
    };
    let mut work: Vec<(
        SteeringInput,
        Option<pet_store::PendingSteeringRecord>,
        SteeringSource,
    )> = Vec::new();
    for input in queued_inputs {
        let dedup = DedupKey::from_identity(identity, &input.submission_id);
        let pending = store.pending_steering(&dedup)?;
        let source = SteeringSource::from_queue(queue, &input, pending.as_ref());
        handled.insert(input.submission_id.clone());
        work.push((input, pending, source));
    }
    for record in pending_rows {
        if handled.contains(&record.submission_id) {
            continue;
        }
        let (input, source) = pending_steering_input(store, &record)?;
        work.push((input, Some(record), source));
    }
    for (input, pending, source) in work {
        // `close` is irrelevant here: `admit_only` never writes the terminal `state_event`, so
        // the prepared deferred/drained split is unused.
        let step = SteeringStep::prepare(
            &input,
            identity,
            false,
            source.source_kind.clone(),
            source.machine_subtype.clone(),
        )?;
        let id = step.submission_id.clone();
        let (status, already_terminal, published) = step.admit_only(store, identity, display)?;
        events_written += published;
        let origin = source.origin(&id);
        let generation = pending.as_ref().map(|record| record.generation);
        if already_terminal {
            // Another pass already settled this submission. Reflect its verdict on the queue and
            // the pending row, and do not hold it for this caller to settle a second time.
            match SteeringStatus::parse(&status) {
                Some(SteeringStatus::Drained) => {
                    queue.adopt(&id, generation, origin, false);
                    resolve_pending_row(store, &step.dedup, pet_store::PENDING_STEERING_DRAINED)?;
                }
                Some(SteeringStatus::Deferred) => {
                    queue.adopt(&id, generation, origin, true);
                    resolve_pending_row(store, &step.dedup, pet_store::PENDING_STEERING_DEFERRED)?;
                    if origin.is_user() {
                        admitted.push(id);
                    }
                }
                _ => {}
            }
            continue;
        }
        // Accepted but not terminal: take it from the queue (so it is not offered again) and
        // hold it for the caller to settle once the request outcome is known. The durable row
        // stays `pending` until then.
        queue.adopt(&id, generation, origin, false);
        settlements.push(ProvisionalSteering {
            dedup: step.dedup.clone(),
            submission_id: id.clone(),
            accepted_at: input.steering_receipt.accepted_at.clone(),
            target_turn_id: input.steering_receipt.target_turn_id.clone(),
        });
        admitted.push(id);
    }
    Ok((admitted, settlements, events_written))
}

/// Settles provisional admissions `drained`, once a request that carried them has been sent.
///
/// The admission withheld its terminal verdict; `drained` here is the truth that request proved —
/// the correction reached the model. The pending row is resolved `drained` too, so the closing
/// pass does not also name it deferred. A provisional admission whose request never left the
/// harness is simply not passed here: its row stays `pending` and the closing pass defers it.
pub(crate) fn settle_provisional_steering(
    store: &Store,
    identity: &Identity,
    settlements: Vec<ProvisionalSteering>,
) -> Result<(), LoopError> {
    for item in settlements {
        let receipt = crate::SteeringReceipt {
            submission_id: item.submission_id.clone(),
            accepted_at: item.accepted_at.clone(),
            target_turn_id: item.target_turn_id.clone(),
            status: SteeringStatus::Drained,
            reason: None,
        };
        let event = NewEvent::new(
            steering_receipt_event_id(
                identity,
                &item.submission_id,
                SteeringStatus::Drained.as_str(),
            ),
            Category::SteeringReceipt,
            identity,
            serde_json::to_value(&receipt)
                .map_err(|error| LoopError::Internal(error.to_string()))?,
        );
        // Conditional on `accepted`: a concurrent pass that already moved the receipt is left
        // untouched, and the pending row is resolved to match the receipt it actually wrote.
        store.append_steering_receipt_published(event, Some(SteeringStatus::Accepted.as_str()))?;
        resolve_pending_row(store, &item.dedup, pet_store::PENDING_STEERING_DRAINED)?;
    }
    Ok(())
}

/// Resolves a pending steering row to its terminal state, naming the admission it settled under.
fn resolve_pending_row(store: &Store, dedup: &DedupKey, state: &str) -> Result<(), LoopError> {
    let admitted_event = store
        .admission(dedup)?
        .and_then(|entry| entry.admitted_event_id);
    store.resolve_pending_steering(dedup, state, admitted_event.as_deref())?;
    Ok(())
}

/// The one reason a closing turn gives for not replaying a correction.
pub fn deferred_steering_reason() -> &'static str {
    "the turn closed before this steering was replayed"
}

/// A receipt must not rest at `accepted`.
///
/// `accepted` is written by the admission transaction; `drained`/`deferred` is a later
/// append. A process that dies between them leaves a receipt no event will move again.
/// Recovery is that mover, and it does not guess: the branch already says whether the
/// model answered after the admission. An answer after it means the correction was
/// replayed (`drained`); no answer means the branch still owes it to the next turn
/// (`deferred`), which is also what the terminal's pending list will say.
///
/// The transition is conditional on `accepted`, so a pass that got there first leaves
/// the log untouched and this function counts nothing.
fn converge_steering_receipts(
    store: &Store,
    identity: &Identity,
    turn: &pet_store::TurnRow,
    display: &dyn DisplaySink,
) -> Result<u64, LoopError> {
    let events = store.read_all_events(&turn.session_id, &turn.branch_id)?;
    let last_answer = events
        .iter()
        .filter(|event| event.category == Category::ModelMessage)
        .map(|event| event.sequence)
        .max();
    let mut written = 0;
    for record in
        store.steering_receipts_for_turn(&turn.session_id, &turn.branch_id, &turn.turn_id)?
    {
        if crate::SteeringStatus::parse(&record.status) != Some(crate::SteeringStatus::Accepted) {
            continue;
        }
        let mut state = crate::SteeringReceipt::from_durable(&record).ok_or_else(|| {
            LoopError::Internal(format!(
                "steering {} has a receipt that does not decode",
                record.submission_id
            ))
        })?;
        let delivered = last_answer.is_some_and(|sequence| sequence > record.sequence);
        state.status = if delivered {
            crate::SteeringStatus::Drained
        } else {
            crate::SteeringStatus::Deferred
        };
        state.reason = (!delivered).then(|| deferred_steering_reason().to_string());
        let event = NewEvent::new(
            steering_receipt_event_id(identity, &record.submission_id, state.status.as_str()),
            Category::SteeringReceipt,
            identity,
            serde_json::to_value(&state).map_err(|error| LoopError::Internal(error.to_string()))?,
        );
        if append_published(store, &turn.session_id, &turn.branch_id, display, |_gate| {
            match store
                .append_steering_receipt(event, Some(crate::SteeringStatus::Accepted.as_str()))?
            {
                pet_store::SteeringReceiptAppend::Appended(record) => {
                    let through = record.sequence;
                    Ok((true, Some(through)))
                }
                // A concurrent pass already moved the receipt; publishing through its
                // sequence still makes visible whatever that pass left durable and
                // unpublished, and the batch is displayed here.
                pet_store::SteeringReceiptAppend::Unchanged(record) => {
                    let through = record.sequence;
                    Ok((false, Some(through)))
                }
            }
        })? {
            written += 1;
        }
    }
    Ok(written)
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

/// Appends one batch and publishes it as a single step while the branch's publication gate is
/// held, handing every newly published envelope to `display` in sequence order before the gate
/// is released.
///
/// The gate is what keeps the three statements one step. `publish_through` runs as a watermark,
/// so a producer that published between another producer's append and its publish would make
/// that producer's rows visible on its own behalf — the appending producer's display would then
/// come out empty, and its rows would reach the live stream through a sink that is not the one
/// carrying its claim/quiescence callbacks. Holding the gate across append, publish and display
/// is the ordered mechanism: no participant is skipped, and nothing is announced out of order.
///
/// `append` answers with the value this call returns and the watermark to publish through;
/// `None` means it wrote nothing, so there is nothing to make visible.
fn append_published<T>(
    store: &Store,
    session_id: &str,
    branch_id: &str,
    display: &dyn DisplaySink,
    append: impl FnOnce(&pet_store::BranchPublish<'_>) -> Result<(T, Option<u64>), StoreError>,
) -> Result<T, LoopError> {
    let value = store.with_branch_publish_lock(session_id, branch_id, |gate| {
        let (value, through) = append(gate)?;
        let Some(through) = through else {
            return Ok(value);
        };
        pet_kernel::failpoint::hit(SETTLEMENT_AFTER_APPEND);
        publish_locked(gate, session_id, branch_id, through, display)?;
        Ok(value)
    })?;
    Ok(value)
}

/// Publishes everything durable up to `through` and displays the batch, under the gate.
fn publish_through_displayed(
    store: &Store,
    session_id: &str,
    branch_id: &str,
    through: u64,
    display: &dyn DisplaySink,
) -> Result<Vec<pet_kernel::event::EventEnvelope>, LoopError> {
    let published = store.with_branch_publish_lock(session_id, branch_id, |gate| {
        publish_locked(gate, session_id, branch_id, through, display)
    })?;
    Ok(published)
}

/// Publishes up to `through` from inside a gate the caller already holds, and displays every
/// envelope the publish makes visible, in log order.
///
/// One implementation of "publish and announce" for every recovery producer: the batch that
/// has to be announced is exactly the batch `publish_through` returns, so a producer never has
/// to read a row back to learn what it made visible.
fn publish_locked(
    gate: &pet_store::BranchPublish<'_>,
    session_id: &str,
    branch_id: &str,
    through: u64,
    display: &dyn DisplaySink,
) -> Result<Vec<pet_kernel::event::EventEnvelope>, StoreError> {
    let published = gate.publish_through(session_id, branch_id, through)?;
    for event in &published {
        display.durable(event);
    }
    Ok(published)
}

fn settlement_identity(
    store: &Store,
    instance_identity: &Identity,
    turn: &pet_store::TurnRow,
) -> Result<Identity, LoopError> {
    let owns_target_scope = instance_identity.session_id == turn.session_id
        && instance_identity.branch_id == turn.branch_id
        && instance_identity.turn_id.as_deref() == Some(turn.turn_id.as_str());
    let backend_id = if owns_target_scope {
        instance_identity.backend_id.clone()
    } else {
        pet_store::tasks::branch_history_backend_of(store, &turn.session_id, &turn.branch_id)?
    };
    Ok(Identity {
        backend_id,
        session_id: turn.session_id.clone(),
        branch_id: turn.branch_id.clone(),
        turn_id: Some(turn.turn_id.clone()),
        request_id: None,
        operation_id: None,
        ..instance_identity.clone()
    })
}

impl ChildDeadline {
    fn snapshot(
        self,
        store: &Store,
        identity: &Identity,
        turn: &pet_store::TurnRow,
        usage: &TurnUsage,
        tool_executions: usize,
        reason: &ReasonCode,
    ) -> Result<pet_store::BlobPut, LoopError> {
        let fired_at = pet_kernel::time::format_rfc3339_millis(self.fired_at_ms);
        let mut measured = 0u64;
        let mut estimated = 0u64;
        let mut rounds = std::collections::BTreeSet::new();
        for row in &usage.requests {
            measured = measured.saturating_add(row["totalTokens"].as_u64().unwrap_or_default());
            for field in ["inputTokens", "outputTokens"] {
                estimated =
                    estimated.saturating_add(row["estimated"][field].as_u64().unwrap_or_default());
            }
            if matches!(row["requestKind"].as_str(), Some("planner" | "answer")) {
                if let Some(id) = row["requestId"].as_str() {
                    rounds.insert(id);
                }
            }
        }
        // The outer timer witnesses the threshold crossing. The live progress
        // ledger is gone, so label the required shape fields as lower bounds.
        let snapshot = json!({
            "recordKind": "budget_snapshot",
            "schemaVersion": "g1-turn-lifecycle-v1",
            "recordId": format!("budget:{}", suffix(&turn.turn_id)),
            "turnId": turn.turn_id,
            "recordedAt": fired_at,
            "identity": identity,
            "budgetMeasurement": {
                "turnId": turn.turn_id,
                "scope": {"meteringSince": turn.started_at, "source": "durable_event_projection"},
                "trigger": {
                    "code": reason.code, "dimension": "wall_clock",
                    "observed": self.elapsed_ms, "limit": self.wall_clock_ms,
                    "firedAt": fired_at,
                    "detail": "Child hard deadline; outer timer includes waits. Shape counters are lower bounds; runner ceilings unavailable."
                },
                "measured": {
                    "wallClock": {"usedMs": self.elapsed_ms, "budgetMs": self.wall_clock_ms, "approvalWaitMs": 0},
                    "modelRequests": {"used": usage.requests.len(), "budget": null},
                    "tokens": {
                        "used": measured.saturating_add(estimated), "measured": measured,
                        "estimated": estimated, "budget": 0, "usageComplete": usage.usage_complete,
                        "missingRequestIds": usage.missing_request_ids
                    },
                    "effectiveProgress": {"stallSteps": 0, "budget": 0, "lastProgressAt": null},
                    "repeatFingerprint": {"maxRepeats": 0, "budget": 0},
                    "consecutiveFailures": {"max": 0, "budget": 0, "byClass": []}
                },
                "notMetered": [
                    {"dimension": "cost", "reason": "no pricing table"},
                    {"dimension": "user_budget", "reason": "no separate cost budget"},
                    {"dimension": "tool_resources", "reason": "no resource meter in deadline capture"}
                ],
                "rounds": rounds.len().max(1),
                "modelCalls": usage.requests.len(),
                "toolExecutions": tool_executions
            }
        });
        // Owned by the caller: the terminal that names this snapshot is appended after this
        // returns, and the claim has to outlive the gap.
        Ok(store.put_blob_owned(&serde_json::to_vec(&snapshot).expect("snapshot serializes"))?)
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
        let identity = settlement_identity(store, instance_identity, turn)?;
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
        // Pending steering accepted for this dead turn is materialized before the receipt
        // pass: its text must reach the branch and its receipt must converge on the same
        // facts the evidence pass just read.
        materialize_pending_steering(store, &identity, display)?;
        // A receipt the dead process accepted but never moved on is finished here: after
        // the evidence pass has read (and reported on) the log, and before the terminal
        // says what the turn did with the correction. Doing it earlier would make this
        // path the one that trips over an unreadable log, ahead of the pass that has to
        // report it as inconclusive.
        converge_steering_receipts(store, &identity, turn, display)?;
        let (partial_results_put, partial_results_digest) =
            crate::partial_results_record_owned(store, &turn.turn_id, &committed)?;
        let partial_results_ref = partial_results_put
            .as_ref()
            .map(|put| put.reference().clone());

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

        let (terminal_state, budget_snapshot_put) = match cause {
            SettlementCause::ChildDeadline(deadline) if !side_effect_unknown => {
                let captured = usage.as_ref().ok_or_else(|| {
                    LoopError::Internal("child deadline requires captured usage".into())
                })?;
                let executed = operations
                    .iter()
                    .filter(|op| {
                        matches!(
                            op.state,
                            OperationState::Started
                                | OperationState::Observed
                                | OperationState::Committed
                                | OperationState::Reconciled
                        )
                    })
                    .count();
                let snapshot =
                    deadline.snapshot(store, &identity, turn, captured, executed, &codes[0])?;
                (TerminalState::BudgetExhausted, Some(snapshot))
            }
            _ => (TerminalState::Failed, None),
        };
        let budget_snapshot_ref = budget_snapshot_put
            .as_ref()
            .map(|put| put.reference().clone());
        let terminal_payload = serde_json::to_value(TurnTerminalPayload {
            turn_id: turn.turn_id.clone(),
            terminal_state,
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
            budget_snapshot_ref,
            // Only a live deadline owner captured usage. A restart cannot infer zero spend.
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
        let settlement_put = store.put_blob_owned(
            serde_json::to_string_pretty(&settlement_record)
                .unwrap_or_default()
                .as_bytes(),
        )?;
        let settlement_ref = settlement_put.reference().clone();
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
        let terminal_event = append_published(
            store,
            &identity.session_id,
            &identity.branch_id,
            display,
            |_gate| {
                let written =
                    store.append_audited_operation_settlement(events, projections, audits)?;
                let terminal = written.last().cloned().ok_or_else(|| {
                    StoreError::IllegalState("recovery wrote no terminal event".into())
                })?;
                let through = written.iter().map(|event| event.sequence).max();
                Ok((terminal, through))
            },
        )?;
        // The batch above is durable and is what names all three digests, so each claim has
        // done its job. Until here they kept a collection from removing bytes a record was
        // about to reference.
        for put in [partial_results_put, budget_snapshot_put]
            .into_iter()
            .flatten()
        {
            put.adopt();
        }
        settlement_put.adopt();
        let state = terminal_event.payload["terminalState"]
            .as_str()
            .ok_or_else(|| {
                LoopError::Internal("recovery terminal does not name its state".into())
            })?;
        store.record_turn_terminal(&turn.turn_id, state, &terminal_event.event_id)?;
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
            terminal_state,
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
    fn closing_steering_persists_accepted_then_deferred_before_terminal() {
        let root = std::env::temp_dir().join(format!("pet-steering-close-{}", std::process::id()));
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
            "session:steer",
            "branch:main",
        )
        .with_turn("turn:steer");
        store
            .record_turn_start(&identity, "turn:steer", None)
            .unwrap();
        let submission_id = "submission:steer-close";
        let payload = json!({"text":"keep this correction"});
        let dedup = DedupKey::from_identity(&identity, submission_id);
        let receipt = match store
            .accept_submission(&dedup, &payload, "receipt:steer-close", None)
            .unwrap()
        {
            pet_kernel::AcceptOutcome::New(receipt)
            | pet_kernel::AcceptOutcome::Duplicate(receipt) => receipt,
            pet_kernel::AcceptOutcome::Conflict { .. } => panic!("unexpected conflict"),
        };
        let queue = crate::SharedSteering::new();
        queue.offer(crate::SteeringInput {
            submission_id: submission_id.into(),
            steering_receipt: crate::SteeringReceipt {
                submission_id: submission_id.into(),
                accepted_at: receipt.accepted_at.clone(),
                target_turn_id: Some("turn:steer".into()),
                status: crate::SteeringStatus::Accepted,
                reason: None,
            },
            receipt,
            text: "keep this correction".into(),
        });
        flush_steering(&store, &identity, &queue, &NullDisplay, true).unwrap();
        let receipt_states: Vec<String> = store
            .read_all_events("session:steer", "branch:main")
            .unwrap()
            .into_iter()
            .filter(|event| event.category == Category::SteeringReceipt)
            .map(|event| event.payload["status"].as_str().unwrap().to_string())
            .collect();
        assert_eq!(receipt_states, ["accepted", "deferred"]);
        assert!(queue.drain().is_empty());
        drop(store);
        std::fs::remove_dir_all(root).unwrap();
    }

    fn steering_input(
        store: &Store,
        identity: &Identity,
        submission_id: &str,
        receipt_id: &str,
    ) -> crate::SteeringInput {
        let payload = json!({"text": "keep this correction"});
        let dedup = DedupKey::from_identity(identity, submission_id);
        let receipt = match store
            .accept_submission(&dedup, &payload, receipt_id, None)
            .unwrap()
        {
            pet_kernel::AcceptOutcome::New(receipt)
            | pet_kernel::AcceptOutcome::Duplicate(receipt) => receipt,
            pet_kernel::AcceptOutcome::Conflict { .. } => panic!("unexpected conflict"),
        };
        crate::SteeringInput {
            submission_id: submission_id.into(),
            steering_receipt: crate::SteeringReceipt {
                submission_id: submission_id.into(),
                accepted_at: receipt.accepted_at.clone(),
                target_turn_id: identity.turn_id.clone(),
                status: crate::SteeringStatus::Accepted,
                reason: None,
            },
            receipt,
            text: "keep this correction".into(),
        }
    }

    /// The two halves a steering admission writes before any terminal state exists.
    fn admit_steering_without_a_terminal(
        store: &Store,
        identity: &Identity,
        submission_id: &str,
        receipt_id: &str,
    ) -> crate::SteeringInput {
        let input = steering_input(store, identity, submission_id, receipt_id);
        let mut accepted = input.steering_receipt.clone();
        accepted.status = crate::SteeringStatus::Accepted;
        accepted.reason = None;
        let content_ref = store.put_blob(input.text.as_bytes()).unwrap();
        store
            .append_admitted_intent_with_events(
                NewEvent::new(
                    format!(
                        "event:steering-{}",
                        pet_kernel::canonical::sha256_hex(input.receipt.receipt_id.as_bytes())
                    ),
                    Category::UserIntent,
                    identity,
                    json!({
                        "submissionId": input.submission_id,
                        "acceptanceReceiptRef": input.receipt.receipt_id,
                        "intentKind": "steering",
                        "sourceKind": "ui",
                        "payloadDigest": input.receipt.payload_digest,
                        "canonicalizationVersion": "g1-cjson-v1",
                        "contentRef": content_ref,
                    }),
                ),
                vec![NewEvent::new(
                    format!("event:steering-receipt-{}", suffix(&input.submission_id)),
                    Category::SteeringReceipt,
                    identity,
                    serde_json::to_value(&accepted).unwrap(),
                )],
            )
            .unwrap();
        input
    }

    fn receipt_states(store: &Store, session_id: &str, branch_id: &str) -> Vec<String> {
        store
            .read_all_events(session_id, branch_id)
            .unwrap()
            .into_iter()
            .filter(|event| event.category == Category::SteeringReceipt)
            .map(|event| event.payload["status"].as_str().unwrap().to_string())
            .collect()
    }

    #[test]
    fn concurrent_drain_and_close_flush_agree_on_one_receipt() {
        let root = std::env::temp_dir().join(format!("pet-steering-race-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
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
            "session:race",
            "branch:main",
        )
        .with_turn("turn:race");
        store
            .record_turn_start(&identity, "turn:race", None)
            .unwrap();
        let input = steering_input(&store, &identity, "submission:race", "receipt:race");

        let flush = |close: bool| {
            let store = store.clone();
            let identity = identity.clone();
            let queue = crate::SharedSteering::new();
            queue.offer(input.clone());
            std::thread::spawn(move || {
                let (ids, _) =
                    flush_steering(&store, &identity, &queue, &NullDisplay, close).expect("flush");
                let status = store
                    .steering_receipt("session:race", "branch:main", "submission:race")
                    .expect("read receipt")
                    .expect("receipt");
                (ids, status.status, queue.deferred_at_close())
            })
        };
        let drain = flush(false);
        let close = flush(true);
        let drain = drain.join().expect("drain pass");
        let close = close.join().expect("close pass");
        assert_eq!(drain.0, ["submission:race".to_string()]);
        assert_eq!(
            close.0,
            if close.1 == "deferred" {
                vec!["submission:race".to_string()]
            } else {
                Vec::new()
            },
            "a close that lost the race to a drain must not name it as pending"
        );
        assert_eq!(
            drain.1, close.1,
            "both passes must read the same durable conclusion"
        );
        assert_eq!(
            close.2,
            if close.1 == "deferred" {
                vec!["submission:race".to_string()]
            } else {
                Vec::new()
            },
            "the close pass names the correction exactly when the log says it was deferred"
        );

        let states = receipt_states(&store, "session:race", "branch:main");
        assert_eq!(
            states.len(),
            2,
            "accepted plus exactly one terminal: {states:?}"
        );
        assert_eq!(states[0], "accepted");
        assert_eq!(states[1], drain.1);
        assert!(matches!(states[1].as_str(), "drained" | "deferred"));

        // A third pass, after both settled, is a pure read: no event, no conflict.
        let before = store
            .read_all_events("session:race", "branch:main")
            .unwrap()
            .len();
        let queue = crate::SharedSteering::new();
        queue.offer(input);
        let (ids, written) = flush_steering(&store, &identity, &queue, &NullDisplay, true).unwrap();
        assert_eq!(
            ids,
            if drain.1 == "deferred" {
                vec!["submission:race".to_string()]
            } else {
                Vec::new()
            },
            "a retry reports the correction only while the log still owes it"
        );
        assert_eq!(written, 0);
        assert_eq!(
            store
                .read_all_events("session:race", "branch:main")
                .unwrap()
                .len(),
            before
        );
        drop(store);
        std::fs::remove_dir_all(root).unwrap();
    }

    /// A store written before the receipt became its own event — or one where the crash
    /// landed between the admission and that event — has an admission and no receipt.
    /// Flushing must repair the pair, not strand the submission.
    #[test]
    fn flush_repairs_an_admission_that_has_no_receipt_event() {
        let root = std::env::temp_dir().join(format!("pet-steering-legacy-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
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
            "session:legacy",
            "branch:main",
        )
        .with_turn("turn:legacy");
        store
            .record_turn_start(&identity, "turn:legacy", None)
            .unwrap();
        let input = steering_input(&store, &identity, "submission:legacy", "receipt:legacy");
        store
            .append_admitted_intent(NewEvent::new(
                format!(
                    "event:steering-{}",
                    pet_kernel::canonical::sha256_hex(input.receipt.receipt_id.as_bytes())
                ),
                Category::UserIntent,
                &identity,
                json!({
                    "submissionId": "submission:legacy",
                    "acceptanceReceiptRef": input.receipt.receipt_id,
                    "intentKind": "steering",
                    "sourceKind": "ui",
                    "payloadDigest": input.receipt.payload_digest,
                    "canonicalizationVersion": "g1-cjson-v1",
                    "steeringReceipt": input.steering_receipt,
                }),
            ))
            .unwrap();
        assert!(store
            .steering_receipt("session:legacy", "branch:main", "submission:legacy")
            .unwrap()
            .is_none());

        let queue = crate::SharedSteering::new();
        queue.offer(input);
        let (ids, _) = flush_steering(&store, &identity, &queue, &NullDisplay, false).unwrap();
        assert_eq!(ids, ["submission:legacy".to_string()]);
        assert_eq!(
            receipt_states(&store, "session:legacy", "branch:main"),
            ["accepted", "drained"]
        );
        drop(store);
        std::fs::remove_dir_all(root).unwrap();
    }

    /// The crash window the review named: `accepted` committed, no terminal state, and
    /// the process gone. Reopening and recovering must finish the transition, and a
    /// second recovery must find nothing left to do.
    #[test]
    fn a_receipt_left_at_accepted_converges_after_reopen() {
        let root = std::env::temp_dir().join(format!("pet-steering-crash-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        {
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
                "session:crash",
                "branch:main",
            )
            .with_turn("turn:crash");
            store
                .record_turn_start(&identity, "turn:crash", None)
                .unwrap();
            admit_steering_without_a_terminal(
                &store,
                &identity,
                "submission:crash",
                "receipt:crash",
            );
            assert_eq!(
                store
                    .steering_receipt("session:crash", "branch:main", "submission:crash")
                    .unwrap()
                    .unwrap()
                    .status,
                "accepted"
            );
            assert!(store
                .turn("turn:crash")
                .unwrap()
                .unwrap()
                .terminal_state
                .is_none());
        }

        let store = Store::open(pet_store::StoreOptions::new(
            &root,
            "profile:test",
            "instance:next",
            2,
        ))
        .unwrap();
        let identity = Identity::new(
            "profile:test",
            "instance:next",
            2,
            "backend:test",
            "session:crash",
            "branch:main",
        );
        let outcome = recover(&store, &identity).unwrap();
        assert_eq!(outcome.settled.len(), 1);
        assert_eq!(outcome.model_calls, 0);

        let durable = store
            .steering_receipt("session:crash", "branch:main", "submission:crash")
            .unwrap()
            .expect("receipt survives");
        assert_eq!(durable.status, "deferred");
        assert!(durable.reason.is_some());
        assert_eq!(
            receipt_states(&store, "session:crash", "branch:main"),
            ["accepted", "deferred"],
            "the receipt is no longer an orphan: exactly one terminal state follows it"
        );
        assert_eq!(
            store
                .turn("turn:crash")
                .unwrap()
                .unwrap()
                .terminal_state
                .as_deref(),
            Some("failed")
        );
        let terminal = store
            .durable_turn_terminal("session:crash", "branch:main", "turn:crash")
            .unwrap()
            .expect("terminal");
        let pending: Vec<&str> = terminal.payload["pendingItems"]
            .as_array()
            .unwrap()
            .iter()
            .map(|item| item.as_str().unwrap())
            .collect();
        assert!(
            pending.iter().any(|item| item.contains("submission:crash")),
            "the terminal must name the correction it kept: {pending:?}"
        );

        let before = store
            .read_all_events("session:crash", "branch:main")
            .unwrap()
            .len();
        recover(&store, &identity).unwrap();
        assert_eq!(
            store
                .read_all_events("session:crash", "branch:main")
                .unwrap()
                .len(),
            before,
            "a second recovery writes nothing"
        );
        drop(store);
        std::fs::remove_dir_all(root).unwrap();
    }

    /// A correction the model did answer before the crash was delivered; the convergent
    /// state is `drained`, and the terminal must not claim it is still owed.
    #[test]
    fn a_receipt_answered_before_the_crash_converges_to_drained() {
        let root =
            std::env::temp_dir().join(format!("pet-steering-answered-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        {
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
                "session:answered",
                "branch:main",
            )
            .with_turn("turn:answered");
            store
                .record_turn_start(&identity, "turn:answered", None)
                .unwrap();
            admit_steering_without_a_terminal(
                &store,
                &identity,
                "submission:answered",
                "receipt:answered",
            );
            store
                .append_events(vec![NewEvent::new(
                    "event:answered-msg",
                    Category::ModelMessage,
                    &identity,
                    json!({
                        "requestId": "request:answered",
                        "providerId": "test",
                        "modelId": "test-model",
                        "finishReason": "stop",
                        "blocks": [{"kind": "text", "text": "answered with the correction"}],
                    }),
                )])
                .unwrap();
        }

        let store = Store::open(pet_store::StoreOptions::new(
            &root,
            "profile:test",
            "instance:next",
            2,
        ))
        .unwrap();
        let identity = Identity::new(
            "profile:test",
            "instance:next",
            2,
            "backend:test",
            "session:answered",
            "branch:main",
        );
        recover(&store, &identity).unwrap();
        let durable = store
            .steering_receipt("session:answered", "branch:main", "submission:answered")
            .unwrap()
            .expect("receipt");
        assert_eq!(durable.status, "drained");
        assert!(durable.reason.is_none());
        assert_eq!(
            receipt_states(&store, "session:answered", "branch:main"),
            ["accepted", "drained"]
        );
        let terminal = store
            .durable_turn_terminal("session:answered", "branch:main", "turn:answered")
            .unwrap()
            .expect("terminal");
        let pending: Vec<&str> = terminal
            .payload
            .get("pendingItems")
            .and_then(serde_json::Value::as_array)
            .map(|items| items.iter().map(|item| item.as_str().unwrap()).collect())
            .unwrap_or_default();
        assert!(
            !pending
                .iter()
                .any(|item| item.contains("submission:answered")),
            "a delivered correction is not pending: {pending:?}"
        );
        drop(store);
        std::fs::remove_dir_all(root).unwrap();
    }

    /// "Receipt first, settlement second" is an order in the log, not a comment: the
    /// cancel settlement's terminal must come after both receipt events.
    #[test]
    fn a_cancelled_turn_writes_receipts_before_its_terminal() {
        let root = std::env::temp_dir().join(format!("pet-steering-order-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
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
            "session:order",
            "branch:main",
        )
        .with_turn("turn:order");
        store
            .record_turn_start(&identity, "turn:order", None)
            .unwrap();
        let queue = crate::SharedSteering::new();
        queue.offer(steering_input(
            &store,
            &identity,
            "submission:order",
            "receipt:order",
        ));
        let cancel = (
            "user_cancel".to_string(),
            pet_kernel::time::now_rfc3339_millis(),
        );
        let settled = settle_live_attempt(LiveAttempt {
            store: &store,
            identity: &identity,
            turn_id: "turn:order",
            cause: SettlementCause::Restart,
            display: &NullDisplay,
            steering: Some(&queue),
            cancelled_batch: None,
            cancel: Some(&cancel),
            owns_attempt: true,
        })
        .unwrap();
        assert_eq!(settled, Some(true));

        let events = store
            .read_all_events("session:order", "branch:main")
            .unwrap();
        let states: Vec<String> = events
            .iter()
            .filter(|event| event.category == Category::SteeringReceipt)
            .map(|event| event.payload["status"].as_str().unwrap().to_string())
            .collect();
        assert_eq!(states, ["accepted", "deferred"]);
        let terminal = events
            .iter()
            .find(|event| event.category == Category::TurnTerminal)
            .expect("terminal");
        let last_receipt = events
            .iter()
            .filter(|event| event.category == Category::SteeringReceipt)
            .map(|event| event.sequence)
            .max()
            .unwrap();
        assert!(
            last_receipt < terminal.sequence,
            "receipts land before the settlement: {last_receipt} vs {}",
            terminal.sequence
        );
        assert_eq!(terminal.payload["terminalState"], "cancelled");
        let pending: Vec<&str> = terminal.payload["pendingItems"]
            .as_array()
            .unwrap()
            .iter()
            .map(|item| item.as_str().unwrap())
            .collect();
        assert!(
            pending.iter().any(|item| item.contains("submission:order")),
            "the settlement names the correction it kept: {pending:?}"
        );
        drop(store);
        std::fs::remove_dir_all(root).unwrap();
    }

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

    #[test]
    fn child_deadline_only_exhausts_budget_after_effects_are_reconciled() {
        let root = std::env::temp_dir().join(format!(
            "pet-deadline-effects-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let store = Store::open(pet_store::StoreOptions::new(
            &root,
            "profile:test",
            "instance:deadline",
            1,
        ))
        .unwrap();
        for (turn_id, expected) in [
            ("turn:unknown-write", TerminalState::Failed),
            ("turn:closed-read", TerminalState::BudgetExhausted),
        ] {
            let identity = Identity::new(
                "profile:test",
                "instance:deadline",
                1,
                "backend:test",
                "session:deadline",
                "branch:main",
            )
            .with_turn(turn_id);
            store.record_turn_start(&identity, turn_id, None).unwrap();
            let unknown = expected == TerminalState::Failed;
            if unknown {
                store
                    .set_operation_state(
                        &identity,
                        "operation:write",
                        OperationState::Unknown,
                        None,
                    )
                    .unwrap();
            } else {
                seed_started_read(&store, &identity, "operation:deadline-read");
            }
            let turn = store.turn(turn_id).unwrap().unwrap();
            let settlement = settle_turn(
                &store,
                &identity,
                &turn,
                SettlementCause::ChildDeadline(ChildDeadline {
                    wall_clock_ms: 700,
                    elapsed_ms: 701,
                    fired_at_ms: pet_kernel::time::now_epoch_millis(),
                }),
                &NullDisplay,
                None,
                Some(TurnUsage {
                    requests: vec![],
                    usage_complete: true,
                    missing_request_ids: vec![],
                }),
            )
            .unwrap()
            .unwrap();
            assert_eq!(settlement.terminal_state, expected);
            let event = store
                .event_by_id(&settlement.terminal_event_id)
                .unwrap()
                .unwrap();
            assert_eq!(event.payload["terminalState"], json!(expected));
            assert_eq!(event.payload["quiescence"]["sideEffectUnknown"], unknown);
            assert_eq!(event.payload["budgetSnapshotRef"].is_null(), unknown);
            if unknown {
                assert_eq!(
                    settlement.reason_codes[0].code,
                    "side_effect_unknown_unresolved"
                );
                assert_eq!(event.payload["quiescence"]["executionQuiescent"], false);
                assert_eq!(
                    event.payload["pendingItems"][0],
                    "operation:write: reconcile required"
                );
            }
        }
        drop(store);
        std::fs::remove_dir_all(root).unwrap();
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
