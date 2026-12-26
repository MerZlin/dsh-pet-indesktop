use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::Duration;

use pet_harness::{Harness, HarnessConfig};
use pet_kernel::event::{
    Attestation, Category, EventEnvelope, OperationState, ReconcileOwner, ResolvedState,
};
use pet_kernel::Identity;
use pet_loop::ReconcileRequest;
use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
use pet_rpc::{
    ApprovalFanoutReply, ApprovalFanoutRequest, Backend, DisplayFanout, Fanout, RpcCode, RpcFault,
};
use pet_store::NewEvent;
use serde_json::json;
use tokio::sync::mpsc;

struct CancelResolutions(
    mpsc::UnboundedSender<EventEnvelope>,
    std::sync::Weak<Harness>,
);

impl Fanout for CancelResolutions {
    fn durable(&self, event: &EventEnvelope) {
        if event.event_id == "event:b-stopped" {
            let id = "submission:before-terminal";
            let payload = json!({"text":"try taking over before terminal"});
            let scope = &event.identity;
            let harness = self.1.upgrade().unwrap();
            let receipt = harness.accept(scope, id, &payload, None).unwrap();
            assert_eq!(
                harness
                    .start_turn(scope, receipt.receipt(), id, &payload)
                    .unwrap_err()
                    .code,
                RpcCode::ProtocolViolation
            );
            assert_eq!(
                harness.running_turn(&scope.session_id, &scope.branch_id),
                scope.turn_id
            );
        }
        if event.category == Category::CancelResolution {
            let _ = self.0.send(event.clone());
        }
    }

    fn display(&self, _update: DisplayFanout) {}

    fn diagnostic(&self, _identity: &Identity, _kind: &str, _note: &str) {}

    fn request_approval<'a>(
        &'a self,
        _request: ApprovalFanoutRequest,
    ) -> pet_kernel::ports::BoxFut<'a, ApprovalFanoutReply> {
        Box::pin(async { panic!("the lease fixture does not request approval") })
    }
}

struct TempRoot(PathBuf);

impl Drop for TempRoot {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

struct Fixture {
    harness: Arc<Harness>,
    identity: Identity,
    resolutions: mpsc::UnboundedReceiver<EventEnvelope>,
    _root: TempRoot,
}

impl Fixture {
    fn new(label: &str) -> Self {
        let root = TempRoot(std::env::temp_dir().join(format!(
            "pet-branch-lease-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        )));
        let workspace = root.0.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let harness = Harness::open(HarnessConfig::new(root.0.join("store"), workspace))
            .expect("open harness")
            .with_provider(Arc::new(ScriptedProvider::new(Script::new(vec![
                ScriptedTurn::text("fixture answer"),
            ]))));
        let harness = Arc::new(harness);
        let identity = harness.instance_identity();
        let (sender, resolutions) = mpsc::unbounded_channel();
        harness.attach_fanout(Arc::new(CancelResolutions(
            sender,
            Arc::downgrade(&harness),
        )));
        Self {
            harness,
            identity,
            resolutions,
            _root: root,
        }
    }

    fn submit_with_id(
        &self,
        submission: &str,
        payload: serde_json::Value,
    ) -> Result<Option<String>, RpcFault> {
        let accepted = Backend::accept(
            self.harness.as_ref(),
            &self.identity,
            submission,
            &payload,
            None,
        )
        .expect("accept submission");
        Backend::start_turn(
            self.harness.as_ref(),
            &self.identity,
            accepted.receipt(),
            submission,
            &payload,
        )
    }

    fn submit(&self, label: &str) -> Result<String, RpcFault> {
        self.submit_with_id(&format!("submission:{label}"), json!({"text": label}))
            .map(|turn| turn.expect("turn id"))
    }

    fn assert_refused(&self, label: &str, turn: &Identity, pending: bool) {
        let refusal = self
            .submit(label)
            .expect_err("the lease excludes another turn");
        assert_eq!(refusal.code, RpcCode::ProtocolViolation);
        let data = refusal.data.expect("branch refusal details");
        assert_eq!(data["runningTurnId"].as_str(), turn.turn_id.as_deref());
        assert_eq!(data["quiescencePending"], pending);
        if pending {
            assert!(data["hint"].is_string());
        }
    }

    async fn finish(&mut self, turn_id: &str, reason: &str, quiescent: bool) {
        Backend::cancel(self.harness.as_ref(), &self.identity, Some(turn_id), reason)
            .expect("cancel turn");
        let resolution = tokio::time::timeout(Duration::from_secs(20), self.resolutions.recv())
            .await
            .expect("cancel resolution deadline")
            .expect("cancel resolution");
        assert_eq!(resolution.identity.turn_id.as_deref(), Some(turn_id));
        assert_eq!(resolution.payload["executionQuiescent"], quiescent);
        let terminal = self
            .harness
            .store()
            .read_turn_terminal(
                &self.identity.session_id,
                &self.identity.branch_id,
                Some(turn_id),
            )
            .expect("read terminal")
            .expect("the turn wrote its terminal");
        assert_eq!(
            terminal.payload["quiescence"]["executionQuiescent"],
            quiescent
        );
    }

    async fn hold(&mut self, label: &str) -> Identity {
        let turn = self.submit(label).expect("turn starts");
        self.finish(&turn, "owner_destroy", false).await;
        self.identity.with_turn(&turn)
    }

    async fn finish_retry(&mut self, label: &str, previous: &Identity) {
        let retry = self.submit(label).expect("the branch accepts another turn");
        assert_ne!(Some(retry.as_str()), previous.turn_id.as_deref());
        self.finish(&retry, "user_stop", true).await;
    }

    // The real turn and terminal already exist. Seed only the operation journal
    // facts, without depending on a platform-specific failure to reap a tool.
    fn seed_operation(&self, turn: &Identity, operation: &str, state: OperationState) {
        let store = self.harness.store();
        let identity = turn.with_operation(operation);
        let event_suffix = operation.replace(':', "-");
        let started = NewEvent::new(
            format!("event:{event_suffix}-started"),
            Category::OperationTransition,
            &identity,
            json!({"operationId": operation, "fromState": "authorized", "toState": "started"}),
        );
        let closure = match state {
            OperationState::Unknown => json!({
                "operationId": operation, "fromState": "started", "toState": "unknown",
                "reconcile": {"method": "manual_required", "resolvedState": "unknown",
                    "reconcileOwner": "next_start", "note": "no execution evidence"},
            }),
            OperationState::Committed => json!({
                "operationId": operation, "fromState": "started", "toState": "committed",
            }),
            _ => panic!("unexpected fixture state: {state:?}"),
        };
        let closed = NewEvent::new(
            format!("event:{event_suffix}-closed"),
            Category::OperationTransition,
            &identity,
            closure,
        );
        let written = store
            .append_events(vec![started, closed])
            .expect("operation journal");
        store
            .publish_through(&turn.session_id, &turn.branch_id, written[1].sequence)
            .expect("publish operation journal");
        store
            .set_operation_state(&identity, operation, state, None)
            .expect("operation projection");
    }

    fn attest(
        &self,
        turn: &Identity,
        operation: &str,
        state: ResolvedState,
    ) -> Result<pet_rpc::ReconcileReply, RpcFault> {
        Backend::reconcile_operation(
            self.harness.as_ref(),
            &ReconcileRequest {
                identity: turn.clone(),
                operation_id: operation.to_string(),
                resolved_state: state,
                note: Some("I checked the operation outcome".to_string()),
                evidence_ref: None,
                reconcile_owner: ReconcileOwner::User,
                attestation: Attestation::UserAttested,
            },
        )
    }
}

// On the current-thread runtime, cancellation is requested before the spawned turn
// is first polled. The resolution is emitted after terminal projection; the turn
// has no yielding step between that notification and its guard dropping.
#[tokio::test(flavor = "current_thread")]
async fn a_refused_submission_retries_same_id_after_the_previous_turn_settles() {
    let mut fixture = Fixture::new("same-submission-retry");
    let first = fixture.submit("first").expect("first turn");
    let submission = "submission:retry-after-refusal";
    let payload = json!({"text": "retry me"});
    let refused = fixture
        .submit_with_id(submission, payload.clone())
        .expect_err("the active turn refuses the new submission");
    assert_eq!(refused.code, RpcCode::ProtocolViolation);
    fixture.finish(&first, "user_stop", true).await;

    let retry = fixture
        .submit_with_id(submission, payload)
        .expect("the accepted-but-unadmitted submission retries")
        .expect("retry starts a real turn");
    assert_ne!(retry, first);
    fixture.finish(&retry, "user_stop", true).await;
}

#[tokio::test(flavor = "current_thread")]
async fn steering_for_an_old_turn_fails_after_that_turn_exits() {
    let mut fixture = Fixture::new("stale-steering");
    let old_turn = fixture.submit("old").expect("old turn");
    fixture.finish(&old_turn, "user_stop", true).await;
    let old_identity = fixture.identity.with_turn(&old_turn);
    let refused = fixture
        .submit_with_id(
            "submission:stale-steering",
            json!({"text": "late steering", "intentKind": "steering", "turnId": old_turn}),
        )
        .expect_err("steering must not become a new turn");
    assert_eq!(refused.code, RpcCode::NotAttached);
    let data = refused.data.expect("stale turn details");
    assert_eq!(data["requestedTurnId"], old_identity.turn_id.unwrap());
    assert_eq!(data["deliveryStatus"]["status"], "undelivered");
    let receipts: Vec<_> = fixture
        .harness
        .store()
        .read_all_events(&fixture.identity.session_id, &fixture.identity.branch_id)
        .unwrap()
        .into_iter()
        .filter(|event| {
            event.category == pet_kernel::event::Category::SteeringReceipt
                && event.payload["submissionId"] == "submission:stale-steering"
        })
        .collect();
    assert_eq!(receipts.len(), 1);
    assert_eq!(receipts[0].payload["status"], "undelivered");
}

#[tokio::test(flavor = "current_thread")]
async fn a_repeated_stale_steering_returns_the_durable_receipt() {
    let mut fixture = Fixture::new("stale-steering-retry");
    let old_turn = fixture.submit("old").expect("old turn");
    fixture.finish(&old_turn, "user_stop", true).await;
    let payload = json!({"text": "late steering", "intentKind": "steering", "turnId": old_turn});
    let first = fixture
        .submit_with_id("submission:stale-steering-retry", payload.clone())
        .expect_err("steering must not become a new turn");
    let retry = fixture
        .submit_with_id("submission:stale-steering-retry", payload)
        .expect_err("the retry is refused the same way");
    assert_eq!(first.code, RpcCode::NotAttached);
    assert_eq!(retry.code, RpcCode::NotAttached);
    assert_eq!(
        first.data, retry.data,
        "a retry must answer with the receipt that is already durable"
    );
    let receipts: Vec<_> = fixture
        .harness
        .store()
        .read_all_events(&fixture.identity.session_id, &fixture.identity.branch_id)
        .unwrap()
        .into_iter()
        .filter(|event| {
            event.category == pet_kernel::event::Category::SteeringReceipt
                && event.payload["submissionId"] == "submission:stale-steering-retry"
        })
        .collect();
    assert_eq!(
        receipts.len(),
        1,
        "a retry must not append a second receipt"
    );
    assert_eq!(receipts[0].payload["status"], "undelivered");
}

#[tokio::test(flavor = "current_thread")]
async fn an_unproven_terminal_holds_the_branch_until_owner_evidence() {
    let mut fixture = Fixture::new("hold");
    let turn_id = fixture.submit("initial").unwrap();
    let turn = fixture.identity.with_turn(&turn_id);
    fixture.assert_refused("retry", &turn, false);
    fixture.finish(&turn_id, "owner_destroy", false).await;
    fixture.assert_refused("retry", &turn, true);
    assert!(fixture.harness.note_execution_quiescent(&turn));
    fixture.finish_retry("retry", &turn).await;
}

#[tokio::test(flavor = "current_thread")]
async fn a_completed_duplicate_is_not_running_and_has_no_second_turn() {
    let mut fixture = Fixture::new("completed-duplicate");
    let submission = "submission:repeat";
    let payload = json!({"text": "same operation"});
    let turn = fixture
        .submit_with_id(submission, payload.clone())
        .expect("first submit")
        .expect("first turn");
    fixture.finish(&turn, "user_stop", true).await;

    assert_eq!(
        Backend::running_turn(
            fixture.harness.as_ref(),
            &fixture.identity.session_id,
            &fixture.identity.branch_id
        ),
        None,
        "a retained settled claim is not an active turn"
    );
    let repeated = fixture
        .submit_with_id(submission, payload)
        .expect("completed duplicate stays successful");
    assert_eq!(
        repeated, None,
        "a completed duplicate does not start another turn"
    );
    assert_eq!(
        fixture
            .harness
            .store()
            .read_all_events(&fixture.identity.session_id, &fixture.identity.branch_id,)
            .expect("events")
            .iter()
            .filter(|event| event.category == Category::UserIntent)
            .count(),
        1,
        "a completed duplicate must not repeat admission side effects"
    );
}

#[tokio::test(flavor = "current_thread")]
async fn a_terminal_proving_quiescence_allows_another_turn_without_evidence() {
    let mut fixture = Fixture::new("settled");
    let turn_id = fixture.submit("initial").unwrap();
    fixture.finish(&turn_id, "user_stop", true).await;
    let turn = fixture.identity.with_turn(&turn_id);
    assert!(!fixture.harness.note_execution_quiescent(&turn));
    fixture.finish_retry("retry", &turn).await;
}

#[tokio::test(flavor = "current_thread")]
async fn stale_execution_evidence_cannot_release_the_current_claim() {
    let mut fixture = Fixture::new("stale-evidence");
    let previous = fixture.hold("previous").await;
    assert!(fixture.harness.note_execution_quiescent(&previous));
    let current = fixture.hold("current").await;
    assert!(!fixture.harness.note_execution_quiescent(&previous));
    fixture.assert_refused("retry", &current, true);
    assert!(fixture.harness.note_execution_quiescent(&current));
    fixture.finish_retry("retry", &current).await;
}

#[tokio::test(flavor = "current_thread")]
async fn closing_the_last_unknown_operation_releases_the_branch() {
    let mut fixture = Fixture::new("last-unknown");
    let turn = fixture.hold("initial").await;
    fixture.seed_operation(&turn, "operation:a", OperationState::Unknown);
    fixture.seed_operation(&turn, "operation:b", OperationState::Unknown);
    fixture.assert_refused("retry", &turn, true);

    let first = fixture
        .attest(&turn, "operation:a", ResolvedState::Committed)
        .unwrap();
    assert_eq!(
        first.outcome.remaining_unknown,
        vec!["operation:b".to_string()]
    );
    assert!(!first.claim_released);
    fixture.assert_refused("retry", &turn, true);

    let last = fixture
        .attest(&turn, "operation:b", ResolvedState::NotExecuted)
        .unwrap();
    assert!(last.outcome.remaining_unknown.is_empty());
    assert!(
        !last.claim_released,
        "owner_destroy still owes its independent stop proof"
    );
    assert!(fixture.harness.note_execution_quiescent(&turn));
    let repeated = fixture
        .attest(&turn, "operation:b", ResolvedState::NotExecuted)
        .unwrap();
    assert!(repeated.outcome.already_recorded);
    assert!(!repeated.claim_released);
    let conflict = fixture
        .attest(&turn, "operation:b", ResolvedState::Committed)
        .unwrap_err();
    assert_eq!(conflict.code, RpcCode::ProtocolViolation);
    assert_eq!(conflict.data.unwrap()["reason"], "already_reconciled");
    fixture.finish_retry("retry", &turn).await;
}

#[tokio::test(flavor = "current_thread")]
async fn reconciling_an_old_turn_cannot_release_the_newer_lease() {
    let mut fixture = Fixture::new("stale-card");
    let previous = fixture.hold("previous").await;
    assert!(fixture.harness.note_execution_quiescent(&previous));
    fixture.seed_operation(&previous, "operation:old", OperationState::Unknown);

    let current = fixture.hold("current").await;
    let old_card = fixture
        .attest(&previous, "operation:old", ResolvedState::Committed)
        .unwrap();
    assert!(old_card.outcome.remaining_unknown.is_empty());
    assert!(!old_card.claim_released);
    fixture.assert_refused("retry", &current, true);
    assert!(fixture.harness.note_execution_quiescent(&current));
    fixture.finish_retry("retry", &current).await;
}

#[tokio::test(flavor = "current_thread")]
async fn a_committed_or_foreign_operation_is_not_manually_closable() {
    let mut fixture = Fixture::new("not-unknown");
    let first = fixture.submit("first").unwrap();
    fixture.finish(&first, "user_stop", true).await;
    let previous = fixture.identity.with_turn(&first);
    fixture.seed_operation(&previous, "operation:done", OperationState::Committed);
    let committed = fixture
        .attest(&previous, "operation:done", ResolvedState::Committed)
        .unwrap_err();
    assert_eq!(committed.code, RpcCode::ProtocolViolation);
    assert_eq!(committed.data.unwrap()["state"], "committed");

    let current = fixture.hold("current").await;
    let foreign = fixture
        .attest(&current, "operation:done", ResolvedState::Committed)
        .unwrap_err();
    assert_eq!(foreign.code, RpcCode::NotAttached);
    assert_eq!(foreign.data.unwrap()["reason"], "scope");
    fixture.assert_refused("retry", &current, true);
    assert!(fixture.harness.note_execution_quiescent(&current));
    fixture.finish_retry("retry", &current).await;
}

#[tokio::test(flavor = "current_thread")]
async fn concurrent_retries_of_an_accepted_submission_share_one_turn_and_intent() {
    let mut fixture = Fixture::new("retry-race");
    let first = fixture.submit("occupant").unwrap();
    let id = "submission:retry-race";
    let payload = json!({"text": "execute exactly once"});
    assert_eq!(
        fixture
            .submit_with_id(id, payload.clone())
            .unwrap_err()
            .code,
        RpcCode::ProtocolViolation
    );
    fixture.finish(&first, "user_stop", true).await;

    let barrier = std::sync::Barrier::new(2);
    let handle = tokio::runtime::Handle::current();
    let accept = || {
        Backend::accept(
            fixture.harness.as_ref(),
            &fixture.identity,
            id,
            &payload,
            None,
        )
        .unwrap()
    };
    let a = accept();
    let b = accept();
    let run = |receipt: pet_kernel::AcceptOutcome| {
        let _runtime = handle.enter();
        barrier.wait();
        Backend::start_turn(
            fixture.harness.as_ref(),
            &fixture.identity,
            receipt.receipt(),
            id,
            &payload,
        )
        .unwrap()
        .unwrap()
    };
    let turn = std::thread::scope(|scope| {
        let left = scope.spawn(|| run(a));
        let right = scope.spawn(|| run(b));
        let turn = left.join().unwrap();
        assert_eq!(turn, right.join().unwrap());
        turn
    });
    fixture.finish(&turn, "user_stop", true).await;
    assert_eq!(fixture.submit_with_id(id, payload).unwrap(), None);
    assert_eq!(
        fixture
            .harness
            .store()
            .read_all_events(&fixture.identity.session_id, &fixture.identity.branch_id)
            .unwrap()
            .iter()
            .filter(|event| event.category == Category::UserIntent
                && event.payload["submissionId"] == id)
            .count(),
        1
    );
}

#[tokio::test(flavor = "current_thread")]
async fn ended_nonquiescent_turn_does_not_acknowledge_another_cancel() {
    let mut fixture = Fixture::new("cancel-ended");
    let old = fixture.hold("owner-destroyed").await;
    let refusal = Backend::cancel(
        fixture.harness.as_ref(),
        &fixture.identity,
        old.turn_id.as_deref(),
        "user_stop",
    )
    .unwrap_err();
    assert_eq!(refusal.code, RpcCode::NotAttached);
    fixture.assert_refused("still-held", &old, true);
}

#[tokio::test(flavor = "current_thread")]
async fn only_the_named_operation_can_close_a_held_claim() {
    let mut fixture = Fixture::new("interleaved-evidence");
    let turn_id = fixture.submit("interleaved").unwrap();
    let turn = fixture.identity.with_turn(&turn_id);
    let a = turn.with_operation("operation:a");
    let b = turn.with_operation("operation:b");
    // The task has not been polled. Its first publish_through will also publish
    // this durable prefix through the normal display/settlement callback.
    fixture.harness.store().append_events(vec![
        NewEvent::new("event:a-unknown", Category::ToolResult, &a, json!({"operationId":"operation:a", "outcome":"outcome_unknown", "pairState":"audit_only", "executionQuiescent":false})),
        NewEvent::new("event:b-stopped", Category::ToolResult, &b, json!({"operationId":"operation:b", "outcome":"succeeded", "pairState":"paired", "executionQuiescent":true})),
    ]).unwrap();
    fixture.finish(&turn_id, "user_stop", true).await;
    assert!(!fixture.harness.note_execution_quiescent(&b));
    fixture.assert_refused("blocked-by-a", &turn, true);
    assert!(fixture.harness.note_execution_quiescent(&a));
    fixture.finish_retry("blocked-by-a", &turn).await;
}

#[tokio::test(flavor = "current_thread")]
async fn steering_accepted_before_cancel_has_one_persisted_body_before_terminal() {
    let mut fixture = Fixture::new("steering-final-drain");
    let turn = fixture.submit("original").unwrap();
    let submission = "submission:one-steer";
    let payload = json!({"turnId":turn, "intentKind":"steering", "text":"keep my correction"});
    for _ in 0..2 {
        assert_eq!(
            fixture
                .submit_with_id(submission, payload.clone())
                .unwrap()
                .as_deref(),
            Some(turn.as_str())
        );
    }
    fixture.finish(&turn, "user_stop", true).await;
    let events = fixture
        .harness
        .store()
        .read_all_events(&fixture.identity.session_id, &fixture.identity.branch_id)
        .unwrap();
    let intents: Vec<_> = events
        .iter()
        .filter(|e| e.category == Category::UserIntent && e.payload["submissionId"] == submission)
        .collect();
    assert_eq!(intents.len(), 1);
    assert_eq!(intents[0].identity.turn_id.as_deref(), Some(turn.as_str()));
    assert_eq!(
        intents[0].payload["contentRef"]["digest"],
        pet_kernel::canonical::sha256_digest(b"keep my correction")
    );
    let terminal = events
        .iter()
        .find(|e| e.category == Category::TurnTerminal)
        .unwrap();
    assert!(terminal.sequence > intents[0].sequence);
    assert!(terminal.payload["pendingItems"]
        .to_string()
        .contains(submission));
}

fn receipt_ids(events: &[EventEnvelope], submission: &str) -> Vec<String> {
    events
        .iter()
        .filter(|event| {
            event.category == Category::SteeringReceipt
                && event.payload["submissionId"] == submission
        })
        .map(|event| event.event_id.clone())
        .collect()
}

#[tokio::test(flavor = "current_thread")]
async fn late_steering_after_a_finished_turn_publishes_its_refusal_and_allows_immediate_recall() {
    let mut fixture = Fixture::new("late-steering-publish");
    let first = fixture.submit("first").expect("first turn");
    fixture.finish(&first, "user_stop", true).await;
    let turn = fixture.submit("old").expect("old turn");
    fixture.finish(&turn, "user_stop", true).await;
    let old_identity = fixture.identity.with_turn(&turn);
    let anchor = fixture
        .harness
        .store()
        .read_all_events(&fixture.identity.session_id, &fixture.identity.branch_id)
        .expect("events")
        .into_iter()
        .find(|event| {
            event.category == Category::UserIntent
                && event.payload["submissionId"] == "submission:old"
        })
        .expect("old user intent")
        .event_id;

    let seen = Arc::new(Mutex::new(Vec::new()));
    let sink = Arc::clone(&seen);
    let harness = Arc::downgrade(&fixture.harness);
    fixture
        .harness
        .store()
        .set_branch_published_notifier(Arc::new(move |event: &EventEnvelope| {
            // A durable fanout callback may re-enter the harness. The turn-start path must
            // not hold the settlement running lock across publication or this deadlocks.
            if event.category == Category::SteeringReceipt {
                if let Some(harness) = harness.upgrade() {
                    let _ = Backend::running_turn(
                        harness.as_ref(),
                        &event.identity.session_id,
                        &event.identity.branch_id,
                    );
                }
            }
            sink.lock().expect("seen").push(event.event_id.clone());
        }));
    fixture
        .harness
        .store()
        .append_events(vec![NewEvent::new(
            "event:foreign-unpublished",
            Category::Branch,
            &old_identity,
            json!({
                "kind": "background_started",
                "taskId": "bg-foreign",
                "revision": 1,
                "program": "probe",
            }),
        )])
        .expect("foreign durable row");

    let submission = "submission:late-steer";
    let refused = fixture
        .submit_with_id(
            submission,
            json!({"text": "late steering", "intentKind": "steering", "turnId": turn}),
        )
        .expect_err("late steering is refused");
    assert_eq!(refused.code, RpcCode::NotAttached);
    let data = refused.data.expect("late steering details");
    assert_eq!(data["requestedTurnId"], json!(turn));
    assert_eq!(data["deliveryStatus"]["status"], "undelivered");

    let events = fixture
        .harness
        .store()
        .read_all_events(&fixture.identity.session_id, &fixture.identity.branch_id)
        .expect("events");
    let receipt = receipt_ids(&events, submission);
    assert_eq!(receipt.len(), 1, "one durable refusal receipt");
    assert!(
        events
            .iter()
            .all(|event| event.watermark.published_at.is_some()),
        "the refusal must not leave an unpublished tail: {:?}",
        events
            .iter()
            .filter(|event| event.watermark.published_at.is_none())
            .map(|event| &event.event_id)
            .collect::<Vec<_>>()
    );
    assert_eq!(
        *seen.lock().expect("seen"),
        vec!["event:foreign-unpublished".to_string(), receipt[0].clone()],
        "the whole published batch is announced once in sequence order"
    );

    let recall = Backend::recall(fixture.harness.as_ref(), &old_identity, &anchor)
        .await
        .expect("recall after the finished turn");
    assert_eq!(
        recall.status, "forked",
        "a late steering refusal must not block an immediate recall/fork: {recall:?}"
    );
}

#[tokio::test(flavor = "current_thread")]
async fn a_retry_publishes_an_existing_unpublished_steering_refusal_once() {
    let mut fixture = Fixture::new("late-steering-retry-publish");
    let turn = fixture.submit("old").expect("old turn");
    fixture.finish(&turn, "user_stop", true).await;
    let old_identity = fixture.identity.with_turn(&turn);

    let seen = Arc::new(Mutex::new(Vec::new()));
    let sink = Arc::clone(&seen);
    fixture
        .harness
        .store()
        .set_branch_published_notifier(Arc::new(move |event: &EventEnvelope| {
            sink.lock().expect("seen").push(event.event_id.clone());
        }));

    let submission = "submission:late-steer-retry";
    let payload = json!({"text": "late steering", "intentKind": "steering", "turnId": turn});
    let accepted = Backend::accept(
        fixture.harness.as_ref(),
        &fixture.identity,
        submission,
        &payload,
        None,
    )
    .expect("accept");
    let receipt_id = pet_loop::recovery::steering_receipt_event_id(
        &fixture.identity,
        submission,
        pet_loop::SteeringStatus::Undelivered.as_str(),
    );
    fixture
        .harness
        .store()
        .append_events(vec![
            NewEvent::new(
                "event:foreign-unpublished",
                Category::Branch,
                &old_identity,
                json!({
                    "kind": "background_started",
                    "taskId": "bg-foreign",
                    "revision": 1,
                    "program": "probe",
                }),
            ),
            NewEvent::new(
                receipt_id.clone(),
                Category::SteeringReceipt,
                &old_identity,
                json!({
                    "submissionId": submission,
                    "acceptedAt": accepted.receipt().accepted_at,
                    "targetTurnId": turn,
                    "status": "undelivered",
                    "reason": "no attached model turn accepted this steering",
                }),
            ),
        ])
        .expect("durable unpublished refusal");

    let first = Backend::start_turn(
        fixture.harness.as_ref(),
        &fixture.identity,
        accepted.receipt(),
        submission,
        &payload,
    )
    .expect_err("late steering is refused");
    let second = Backend::start_turn(
        fixture.harness.as_ref(),
        &fixture.identity,
        accepted.receipt(),
        submission,
        &payload,
    )
    .expect_err("the retry is refused the same way");
    assert_eq!(first.code, RpcCode::NotAttached);
    assert_eq!(first.data, second.data);

    let events = fixture
        .harness
        .store()
        .read_all_events(&fixture.identity.session_id, &fixture.identity.branch_id)
        .expect("events");
    assert_eq!(receipt_ids(&events, submission), vec![receipt_id.clone()]);
    assert!(
        events
            .iter()
            .all(|event| event.watermark.published_at.is_some()),
        "the retry publishes the durable receipt and every earlier unpublished row"
    );
    assert_eq!(
        *seen.lock().expect("seen"),
        vec!["event:foreign-unpublished".to_string(), receipt_id],
        "the retried receipt is announced exactly once with its batch"
    );
}
