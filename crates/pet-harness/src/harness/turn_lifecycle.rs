use std::panic::AssertUnwindSafe;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use futures_util::FutureExt;
use pet_kernel::ports::AcceptanceReceipt;
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{SharedSteering, SteeringInput, TurnControl, TurnRequest};
use pet_rpc::{CancelOutcome, RpcCode, RpcFault};
use serde_json::{json, Value};

use crate::goals::conversation::{Continuation, GoalDisplay};
use crate::{
    parse_budget_top_up, plan_mode_from_payload, store_error, suffix, task_pool_key, Harness,
    RunningTurn, RunningTurnGuard, Settlement,
};

#[derive(Default)]
pub(crate) struct TurnLifecycle {
    turn_counter: AtomicU64,
    /// Serializes durable pending writes against late refusal decisions for one process.
    steering_admission: Mutex<()>,
}

/// Holds one steering admission reservation across the durable pending write.
///
/// The closing pass sets the queue closed and waits for these reservations before reading
/// the last pending rows, so a durable row committed here is never outside its view.
struct AdmissionReservation {
    queue: Arc<SharedSteering>,
    done: bool,
}

impl AdmissionReservation {
    fn reserve(queue: &Arc<SharedSteering>) -> Option<AdmissionReservation> {
        queue.reserve_admission().then(|| AdmissionReservation {
            queue: Arc::clone(queue),
            done: false,
        })
    }

    fn offer(
        mut self,
        input: SteeringInput,
        generation: u64,
        origin: pet_loop::recovery::SteeringOrigin,
    ) -> bool {
        self.done = true;
        self.queue.offer_reserved(input, generation, origin)
    }
}

impl Drop for AdmissionReservation {
    fn drop(&mut self) {
        if !self.done {
            self.queue.release_admission();
        }
    }
}

impl TurnLifecycle {
    pub(crate) fn accept(
        &self,
        harness: &Harness,
        identity: &Identity,
        submission_id: &str,
        payload: &Value,
        client_digest: Option<&str>,
    ) -> Result<AcceptOutcome, RpcFault> {
        harness
            .turn_request(identity, submission_id, payload)
            .map_err(|message| RpcFault::new(RpcCode::InvalidParams, message))?;
        plan_mode_from_payload(payload)
            .map_err(|message| RpcFault::new(RpcCode::InvalidParams, message))?;
        parse_budget_top_up(payload)
            .map_err(|message| RpcFault::new(RpcCode::InvalidParams, message))?;
        Continuation::parse(payload)?;
        let dedup = DedupKey::from_identity(identity, submission_id);
        harness
            .inner
            .store
            .accept_submission(
                &dedup,
                payload,
                &pet_store::derive_receipt_id(&dedup),
                client_digest,
            )
            .map_err(store_error)
    }

    pub(crate) fn start_turn(
        &self,
        harness: &Harness,
        identity: &Identity,
        receipt: &mut AcceptanceReceipt,
        submission_id: &str,
        payload: &Value,
        bind_schedule_host: Option<&mut pet_rpc::server::schedule_host::BindScheduleHost<'_>>,
    ) -> Result<Option<String>, RpcFault> {
        let dedup = DedupKey::from_identity(identity, submission_id);
        let steering = payload["intentKind"] == "steering";
        let _steering_admission = steering.then(|| {
            self.steering_admission
                .lock()
                .unwrap_or_else(|poison| poison.into_inner())
        });
        let key = format!("{}:{}", identity.session_id, identity.branch_id);
        let mut running = harness.inner.settlement.branch(&key);
        if let Some(fault) = crate::compact::submission_refusal(harness, identity) {
            return Err(fault);
        }
        if harness
            .inner
            .store
            .current_history_head(identity)
            .map_err(store_error)?
            .as_deref()
            != Some(identity.branch_id.as_str())
        {
            return Err(RpcFault::new(
                RpcCode::NotAttached,
                "session history has been deleted or replaced",
            ));
        }
        let existing = running.current();
        let admission = harness
            .inner
            .store
            .admission(&dedup)
            .map_err(store_error)?
            .ok_or_else(|| {
                RpcFault::new(RpcCode::InvalidParams, "submission has not been accepted")
            })?;
        if admission.receipt_id != receipt.receipt_id
            || admission.payload_digest != receipt.payload_digest
            || admission.payload_digest
                != pet_kernel::canonical::payload_digest(payload)
                    .map_err(|err| RpcFault::new(RpcCode::InvalidParams, err.to_string()))?
        {
            return Err(RpcFault::new(
                RpcCode::InvalidParams,
                "acceptance does not match submission",
            ));
        }
        if let Some(id) = admission.admitted_event_id.as_deref() {
            *receipt = admission.receipt();
            let owner = harness
                .inner
                .store
                .event_by_id(id)
                .map_err(store_error)?
                .and_then(|event| event.identity.turn_id);
            return Ok(owner.filter(|id| {
                existing.is_some_and(|turn| turn.active() && &turn.active.turn_id == id)
            }));
        }
        if let Some(turn) = existing.filter(|turn| turn.submission.as_ref() == Some(&dedup)) {
            return Ok(turn.active().then(|| turn.active.turn_id.clone()));
        }
        if steering {
            if payload["context"]["structured"]
                .get("originalUserText")
                .is_some()
            {
                return Err(RpcFault::new(
                    RpcCode::InvalidParams,
                    "originalUserText is only accepted on ordinary UI user submissions",
                ));
            }
            let requested = payload["turnId"].as_str();
            if let Some(turn) = existing.filter(|turn| {
                turn.open()
                    && !turn.active.cancel.is_cancelled()
                    && requested.is_none_or(|id| id == turn.active.turn_id)
            }) {
                if let Some(queue) = turn.steering.as_ref() {
                    // The final closing pass sets the queue closed before it reads the last
                    // pending rows. Reserving the admission here makes the durable write and
                    // that closing pass one ordered pair: either this is queued before close,
                    // or the closing pass waits for this write and reads the row as pending,
                    // or the queue was already closed and nothing is persisted.
                    if let Some(reservation) = AdmissionReservation::reserve(queue) {
                        let submission_id: String = submission_id.into();
                        let receipt = admission.receipt();
                        let text = payload["text"].as_str().unwrap_or_default();
                        // The put owns the text bytes until the pending row that names them
                        // commits. Nothing else can end that claim: a record of another turn
                        // that happens to name the same digest is a reference, not an adoption.
                        let content = harness
                            .inner
                            .store
                            .put_blob_owned(text.as_bytes())
                            .map_err(store_error)?;
                        let (source_kind, machine_subtype) =
                            pet_loop::recovery::classify_steering_source(&submission_id, payload);
                        // The queue is only a projection: the replayable fact — target turn,
                        // user generation, text blob and origin — is committed before success
                        // is returned, so a kill before the first flush cannot lose the text.
                        let pending = harness
                            .inner
                            .store
                            .save_pending_steering_owned(
                                pet_store::PendingSteeringSave {
                                    dedup: dedup.clone(),
                                    target_turn_id: turn.active.turn_id.clone(),
                                    receipt_id: receipt.receipt_id.clone(),
                                    accepted_at: receipt.accepted_at.clone(),
                                    payload_digest: admission.payload_digest.clone(),
                                    content_ref: content.reference().clone(),
                                    source_kind: source_kind.to_string(),
                                    machine_subtype: machine_subtype.map(str::to_string),
                                },
                                content,
                            )
                            .map_err(store_error)?;
                        let steering_receipt = pet_loop::SteeringReceipt {
                            submission_id: submission_id.clone(),
                            accepted_at: receipt.accepted_at.clone(),
                            target_turn_id: Some(pending.target_turn_id.clone()),
                            status: pet_loop::SteeringStatus::Accepted,
                            reason: None,
                        };
                        let origin = pet_loop::recovery::SteeringOrigin::from_persisted(
                            &submission_id,
                            source_kind,
                            machine_subtype,
                        );
                        pet_kernel::failpoint::hit(pet_loop::recovery::STEERING_AFTER_PENDING_SAVE);
                        // Low latency keeps the in-memory queue for the blocking wait wake;
                        // the durable fact above is what guarantees delivery after a crash.
                        let queued = reservation.offer(
                            SteeringInput {
                                submission_id: submission_id.clone(),
                                receipt,
                                text: text.into(),
                                steering_receipt,
                            },
                            pending.generation,
                            origin,
                        );
                        if !queued {
                            // The durable row is committed and the closing pass will read
                            // it; the caller still must not be told this reached the running
                            // queue.
                            return Err(RpcFault::new(
                                RpcCode::NotAttached,
                                "the turn stopped accepting steering before this correction \
                                 was queued; it is saved for the next flush",
                            )
                            .with_data(json!({
                                "requestedTurnId": turn.active.turn_id,
                                "deliveryStatus": {
                                    "status": pet_loop::SteeringStatus::Deferred.as_str(),
                                    "reason": pet_loop::recovery::deferred_steering_reason(),
                                },
                            })));
                        }
                        return Ok(Some(turn.active.turn_id.clone()));
                    }
                }
            }
            let reject_receipt =
                requested.is_some() || existing.is_some_and(|turn| !turn.takeable());
            if reject_receipt {
                // A refusal is still branch history, and a durable row left unpublished here
                // blocks an immediate recall/fork. Release the settlement lock before the
                // gated publish: its fanout may re-enter the harness, and the running lock must
                // never be held across the branch publication gate.
                let active_turn_id = existing
                    .filter(|turn| turn.active())
                    .map(|turn| turn.active.turn_id.clone());
                let requested = requested.map(str::to_owned);
                let payload_digest = admission.payload_digest.clone();
                let accepted_at = admission.accepted_at.clone();
                drop(running);
                pet_kernel::failpoint::hit(pet_loop::recovery::STEERING_REJECT_BEFORE_GATE);
                enum LateOutcome {
                    Admitted(pet_store::AdmissionRecord),
                    Accepted(String),
                    Refused(pet_loop::SteeringReceipt, bool),
                }
                let outcome = harness
                    .inner
                    .store
                    .with_branch_publish_lock(&identity.session_id, &identity.branch_id, |gate| {
                        let store = &harness.inner.store;
                        if let Some(fresh) = store
                            .admission(&dedup)?
                            .filter(|entry| entry.admitted_event_id.is_some())
                        {
                            return Ok(LateOutcome::Admitted(fresh));
                        }
                        if let Some(record) = store.steering_receipt(
                            &identity.session_id,
                            &identity.branch_id,
                            submission_id,
                        )? {
                            gate.publish_and_notify(
                                &identity.session_id,
                                &identity.branch_id,
                                record.sequence,
                            )?;
                            let receipt = pet_loop::SteeringReceipt::from_durable(&record)
                                .ok_or_else(|| {
                                    pet_store::StoreError::IllegalState(
                                        "the durable steering receipt does not decode".into(),
                                    )
                                })?;
                            if receipt.status == pet_loop::SteeringStatus::Undelivered {
                                return Ok(LateOutcome::Refused(receipt, false));
                            }
                            let target = receipt
                                .target_turn_id
                                .clone()
                                .or_else(|| requested.clone())
                                .unwrap_or_default();
                            return Ok(LateOutcome::Accepted(target));
                        }
                        if let Some(pending) = store.pending_steering(&dedup)? {
                            if pending.payload_digest != payload_digest {
                                return Err(pet_store::StoreError::IllegalState(
                                    "pending steering payload digest does not match its admission"
                                        .into(),
                                ));
                            }
                            let status = match pending.state.as_str() {
                                pet_store::PENDING_STEERING_DRAINED => {
                                    pet_loop::SteeringStatus::Drained
                                }
                                pet_store::PENDING_STEERING_DEFERRED => {
                                    pet_loop::SteeringStatus::Deferred
                                }
                                _ => pet_loop::SteeringStatus::Accepted,
                            };
                            let deferred = status == pet_loop::SteeringStatus::Deferred;
                            let receipt = pet_loop::SteeringReceipt {
                                submission_id: submission_id.to_string(),
                                accepted_at: pending.accepted_at.clone(),
                                target_turn_id: Some(pending.target_turn_id.clone()),
                                status,
                                reason: deferred
                                    .then(|| pet_loop::recovery::deferred_steering_reason().into()),
                            };
                            if deferred {
                                return Ok(LateOutcome::Refused(receipt, true));
                            }
                            return Ok(LateOutcome::Accepted(pending.target_turn_id));
                        }
                        let undelivered = pet_loop::SteeringReceipt {
                            submission_id: submission_id.to_string(),
                            accepted_at,
                            target_turn_id: requested.clone(),
                            status: pet_loop::SteeringStatus::Undelivered,
                            reason: Some("no attached model turn accepted this steering".into()),
                        };
                        let receipt_event = pet_store::NewEvent::new(
                            pet_loop::recovery::steering_receipt_event_id(
                                identity,
                                submission_id,
                                pet_loop::SteeringStatus::Undelivered.as_str(),
                            ),
                            pet_kernel::event::Category::SteeringReceipt,
                            &identity
                                .clone()
                                .with_turn(requested.as_deref().unwrap_or("turn:unattached")),
                            serde_json::to_value(&undelivered).map_err(|error| {
                                pet_store::StoreError::IllegalState(error.to_string())
                            })?,
                        );
                        // The conditional append and the "never accepted" check are one
                        // transaction: only no current receipt can receive undelivered, and a
                        // concurrent acceptance is answered with its own durable state.
                        let durable = match store.append_steering_receipt(receipt_event, None)? {
                            pet_store::SteeringReceiptAppend::Appended(record)
                            | pet_store::SteeringReceiptAppend::Unchanged(record) => record,
                        };
                        gate.publish_and_notify(
                            &identity.session_id,
                            &identity.branch_id,
                            durable.sequence,
                        )?;
                        let receipt = pet_loop::SteeringReceipt::from_durable(&durable)
                            .ok_or_else(|| {
                                pet_store::StoreError::IllegalState(
                                    "the durable steering receipt does not decode".into(),
                                )
                            })?;
                        if receipt.status == pet_loop::SteeringStatus::Undelivered {
                            Ok(LateOutcome::Refused(receipt, false))
                        } else {
                            Ok(LateOutcome::Accepted(
                                receipt
                                    .target_turn_id
                                    .clone()
                                    .or_else(|| requested.clone())
                                    .unwrap_or_default(),
                            ))
                        }
                    })
                    .map_err(store_error)?;
                return match outcome {
                    LateOutcome::Admitted(fresh) => {
                        let admitted = fresh.admitted_event_id.clone();
                        *receipt = fresh.receipt();
                        let owner = admitted
                            .as_deref()
                            .map(|id| {
                                harness
                                    .inner
                                    .store
                                    .event_by_id(id)
                                    .map(|event| event.and_then(|event| event.identity.turn_id))
                            })
                            .transpose()
                            .map_err(store_error)?
                            .flatten();
                        Ok(owner.filter(|id| active_turn_id.as_deref() == Some(id.as_str())))
                    }
                    LateOutcome::Accepted(target) => Ok(Some(target)),
                    LateOutcome::Refused(receipt, deferred) => {
                        let (message, target) = if deferred {
                            (
                                "the turn stopped accepting steering before this correction \
                                 was queued; it is saved for the next flush",
                                requested.as_deref().or(receipt.target_turn_id.as_deref()),
                            )
                        } else {
                            (
                                "the steering submission has no attached model turn",
                                requested.as_deref(),
                            )
                        };
                        Err(
                            RpcFault::new(RpcCode::NotAttached, message).with_data(json!({
                                "requestedTurnId": target,
                                "deliveryStatus": {
                                    "status": receipt.status.as_str(),
                                    "reason": receipt.reason,
                                },
                            })),
                        )
                    }
                };
            }
        }
        if let Some(fault) = existing.and_then(|turn| turn.refusal(identity)) {
            return Err(fault);
        }
        let counter = self.turn_counter.fetch_add(1, Ordering::SeqCst) + 1;
        let turn_id = format!("turn:{}-{counter}", suffix(submission_id));
        let turn_identity = identity.clone().with_turn(&turn_id);
        let mut request = harness
            .turn_request(&turn_identity, submission_id, payload)
            .map_err(|message| RpcFault::new(RpcCode::InvalidParams, message))?;
        let original_user_text = super::original_user_text(payload, &request)
            .map_err(|message| RpcFault::new(RpcCode::InvalidParams, message))?
            .map(str::to_owned);
        let application_source = super::application_source(payload);
        let top_up_ask = parse_budget_top_up(payload)
            .map_err(|message| RpcFault::new(RpcCode::InvalidParams, message))?;
        let plan_mode = plan_mode_from_payload(payload)
            .map_err(|message| RpcFault::new(RpcCode::InvalidParams, message))?;
        // D3: a submission may carry the one budget top-up its round is allowed. The grant
        // is decided and written **before** the turn is claimed, so a refused top-up never
        // takes the branch and a granted one cannot be forgotten by a crash mid-turn.
        let top_up = match top_up_ask {
            Some(ask) => Some(harness.grant_budget_top_up(identity, &ask, &turn_id)?),
            None => None,
        };
        // Read the context projection **before** admission: a failure here must not leave
        // a goal continuation reserved with a turn that never starts. Admission itself
        // commits the goal and the turn row in one transaction (see `goal_admit`).
        harness
            .store()
            .latest_context_projection(&turn_identity.session_id, &turn_identity.branch_id)
            .map_err(store_error)?;
        let goal = Continuation::parse(payload)?
            .map(|continuation| continuation.admit(harness, &mut request))
            .transpose()?;
        harness.inner.plan.set(&identity.session_id, plan_mode);
        let request = TurnRequest {
            receipt: receipt.clone(),
            ..request
        };
        // The goal admission already committed this turn in the same transaction. Writing it
        // again would add a post-commit failure point for no fact; every other turn writes
        // its first row here.
        if goal.is_none() {
            harness
                .store()
                .record_turn_start(&turn_identity, &turn_id, Some(submission_id))
                .map_err(store_error)?;
        }
        let cancel = CancelToken::new();
        let steering = Arc::new(SharedSteering::new());
        running.install(RunningTurn::new(
            turn_id.clone(),
            cancel.clone(),
            Some(steering.clone()),
            Some(dedup),
        ));
        drop(running);

        let goal_display = Arc::new(GoalDisplay::new(harness.clone(), goal.is_some()));
        // The token the claim was installed with, captured before the terminal: the goal review
        // runs after it, when the claim is sealed and a lookup could follow the branch into the
        // next turn.
        let turn_cancel = cancel.clone();
        let control = TurnControl {
            cancel,
            display: goal_display.clone(),
            approvals: harness.workflow_broker(),
            steering,
        };
        let commit = harness.inner.settlement.commit_port(&turn_identity);
        let owned_harness = harness.clone();
        let key_for_task = key.clone();
        let runner = match &goal {
            Some(goal) => goal.runner(harness, &turn_identity),
            None => harness.budgeted_parent_runner(&turn_identity, top_up.as_ref()),
        };
        let mut runner = match runner {
            Ok(runner) => runner,
            Err(error) => {
                Settlement::finish_settlement_late(harness.clone(), &turn_identity, error.clone());
                drop(RunningTurnGuard {
                    harness: harness.clone(),
                    key: key.clone(),
                    turn_id,
                });
                return Err(RpcFault::new(RpcCode::InternalError, error));
            }
        };
        // A goal continuation is still a user-initiated UI turn: it gets the same
        // `schedule.*` tools and the same host binding as any other such turn. A goal
        // that cannot schedule from inside itself is a secretary that cannot set a
        // reminder — the permission, the pool and the identity are the ones the turn
        // already has, not a second registry.
        if request.source_kind == Some(pet_kernel::SourceKind::Ui)
            && request.intent_kind == pet_kernel::IntentKind::UserMessage
        {
            if let Some(host) = bind_schedule_host.and_then(|bind| bind(&turn_identity)) {
                super::tool_table::ToolTable::register_schedule(&mut runner, host);
            }
        }
        let runner = Arc::new(runner);
        let answered_turn = turn_id.clone();
        // The key this turn's pool is filed under, resolved once: the spawn site above used
        // the same expression, and the end of the turn has to name the same turn.
        let pool_turn = task_pool_key(&turn_identity);
        tokio::spawn(async move {
            let harness = owned_harness;
            // An ordinary turn owns its end from here — its children's sweep and its own pool —
            // after the fold (and the review it may have run), and from `Drop` if the task
            // errors, panics, or is dropped. A goal continuation is a goal attempt and keeps its
            // own lifecycle.
            let mut ordinary = goal.as_ref().is_none().then(|| {
                crate::settlement::OrdinaryTurnLifetime::new(
                    harness.inner.tasks.clone(),
                    pool_turn.clone(),
                )
            });
            // The registry entry is released by this guard, not by a line at the end of
            // the task: a task that unwinds (a poisoned lock, a payload that cannot be
            // serialised) would otherwise leave `running` claiming a turn that no longer
            // exists, and every later submission for that session would be refused with
            // "a turn is already running" forever. The guard leaves a claim awaiting
            // quiescence evidence in place and never drops a newer turn's claim.
            let _release = RunningTurnGuard {
                harness: harness.clone(),
                key: key_for_task.clone(),
                turn_id: turn_id.clone(),
            };
            let report = AssertUnwindSafe(runner.run_turn_with_commit(
                request,
                control,
                original_user_text.as_deref(),
                application_source,
                Some(&commit),
            ))
            .catch_unwind()
            .await;
            let report = match report {
                Ok(report) => {
                    AssertUnwindSafe(async {
                        if let Ok(report) = &report {
                            let folded = match &goal {
                                Some(goal) => {
                                    goal.finish(
                                        &harness,
                                        &turn_identity,
                                        report,
                                        turn_cancel.clone(),
                                    )
                                    .await
                                }
                                None => {
                                    crate::goals::review::finish_parent(
                                        &harness,
                                        &turn_identity,
                                        report,
                                        turn_cancel.clone(),
                                    )
                                    .await
                                }
                            };
                            if let Err(reason) = folded {
                                eprintln!("goal fold {turn_id}: {reason}");
                            }
                        }
                        drop(goal);
                        goal_display.flush();
                        report
                    })
                    .catch_unwind()
                    .await
                }
                Err(panic) => Err(panic),
            };
            let report = match report {
                Ok(report) => report,
                Err(_) => {
                    let _ = harness.inner.tasks.cancel_parent(&pool_turn).await;
                    Settlement::finish_interrupted(
                        harness.clone(),
                        &turn_identity,
                        pet_loop::recovery::SettlementCause::RunnerPanicked,
                        false,
                        "turn runner panicked".into(),
                    );
                    // An ordinary turn's guard owns both halves of its end, and the pool must be
                    // ended even though this task is about to return from a panic.
                    if let Some(lifetime) = ordinary.take() {
                        let _ = lifetime.finish();
                    } else {
                        harness.inner.tasks.end_turn(&pool_turn);
                    }
                    return;
                }
            };
            match &report {
                Ok(report) => {
                    // Only while this turn still owns the branch: once the terminal is
                    // published the next submission may already have taken the claim
                    // over, and a finished turn's answer must not overwrite the newer
                    // turn's display snapshot.
                    harness
                        .inner
                        .settlement
                        .with_owner(&key_for_task, &turn_id, || {
                            // Write the key `display_snapshot` actually reads (the branch
                            // claim key above belongs to `settlement.running`, not `last_text`).
                            // Cancel/fail with no answer of its own must not wipe partial text
                            // the user already saw; a real delivery still updates snapshot.
                            let keep_existing = matches!(
                                report.terminal_state,
                                pet_kernel::event::TerminalState::Cancelled
                                    | pet_kernel::event::TerminalState::Failed
                            ) && report.answer.trim().is_empty();
                            if !keep_existing {
                                if let Ok(mut last) = harness.inner.last_text.lock() {
                                    last.insert(
                                        crate::assistant_display_key(&turn_identity.session_id),
                                        report.answer.clone(),
                                    );
                                }
                            }
                        });
                }
                Err(error) => {
                    // The loop already wrote the terminal record; this line exists so a
                    // turn that could not be settled is never silent. A client that
                    // sees no terminal must be able to tell "the process died" from
                    // "the turn failed", and the audit row is what startup recovery
                    // and `doctor` read.
                    eprintln!("pet-harness: turn {turn_id} failed: {error}");
                    let _ = harness.inner.store.audit(
                        "turn_failed",
                        json!({
                            "turnId": turn_id,
                            "sessionId": key_for_task,
                            "detail": error.to_string(),
                        }),
                    );
                    // ... and the terminal record it is supposed to have written is not
                    // assumed: the finalize path's own write can lose to a lock another
                    // connection holds longer than the store's bounded retry, and that
                    // left the turn `open` forever (H0-VERIFY §1.2 red 1). A turn that
                    // is still open is finished here instead of being dropped.
                    Settlement::finish_settlement_late(
                        harness.clone(),
                        &turn_identity,
                        error.to_string(),
                    );
                }
            }
            // The terminal is durable by now (`run_turn` wrote it before returning), so
            // this is the honest place to age undo copies. It cannot be the terminal
            // *event* hook: that fires while the event is being published, which is
            // before `turns.terminal_at` is written, so a pass there would find every
            // turn still open and skip it.
            Settlement::reclaim_rewind_retention(&harness.inner.store);
            // The turn is over — the fold, and any review it ran, is done — so this is the turn's
            // one finishing sweep and the end of its pool. An error or a dropped task reaches it
            // through the guard instead.
            match ordinary.take() {
                Some(lifetime) => {
                    let _ = lifetime.finish();
                }
                // A goal attempt keeps its own pool lifetime to this point; `end_turn` is safe
                // when the attempt never created one.
                None => {
                    harness.inner.tasks.end_turn(&pool_turn);
                }
            }
        });
        Ok(Some(answered_turn))
    }

    pub(crate) fn cancel(
        &self,
        harness: &Harness,
        identity: &Identity,
        expected_turn: Option<&str>,
        reason: &str,
    ) -> Result<CancelOutcome, RpcFault> {
        let (turn_id, first) =
            harness
                .inner
                .settlement
                .request_stop(identity, expected_turn, reason)?;
        if first {
            harness.close_child_tasks(&turn_id);
        }
        // The ack says "your stop request is recorded"; the sequence it names is
        // the branch's current published high watermark. It never claims the
        // execution stopped — that lands in the terminal record after the tool is
        // reaped.
        let ack = harness
            .inner
            .store
            .high_watermark(&identity.session_id, &identity.branch_id)
            .unwrap_or(0)
            .max(1);
        Ok(CancelOutcome {
            turn_id,
            ack_sequence: ack,
        })
    }

    pub(crate) fn recall<'a>(
        &self,
        harness: &'a Harness,
        identity: &Identity,
        anchor_event_id: &str,
    ) -> pet_rpc::BoxFut<'a, Result<pet_rpc::RecallData, RpcFault>> {
        // The future outlives these borrows: one owned identity and one owned string, so the
        // boxed future borrows nothing but `harness`.
        let identity = identity.clone();
        let anchor = anchor_event_id.to_string();
        Box::pin(async move { harness.recall_message(&identity, &anchor).await })
    }
}
