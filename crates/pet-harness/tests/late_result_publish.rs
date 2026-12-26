//! A late result is one durable audit fact, published under the branch gate.
//!
//! The record is written after the turn is sealed, so nothing in the turn's own loop will
//! ever publish it again: this call is the only producer. These regressions pin that the
//! fact carries an identity derived from the operation it is about (not from the clock),
//! that a retry of the same delivery is the same row, that a contradicting delivery is
//! refused instead of rewriting history, that a delivery naming another branch is refused
//! rather than filed in the wrong log, and that publishing hands every envelope the step
//! made visible to the caller in log order — including rows written by other producers.

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};

use pet_harness::{Harness, HarnessConfig};
use pet_kernel::event::{Category, EventEnvelope, Outcome, TerminalState};
use pet_kernel::ports::{AcceptanceReceipt, PermissionMode, Provider};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
use pet_rpc::{ApprovalFanoutReply, ApprovalFanoutRequest, DisplayFanout, Fanout};
use pet_store::{NewEvent, Store, StoreOptions};

const SESSION: &str = "session:late";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-late-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

struct Fixture {
    root: PathBuf,
    store: Store,
    runner: TurnRunner,
    identity: Identity,
}

impl Fixture {
    fn new(label: &str) -> Fixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:late",
            "instance:late",
            1,
        ))
        .expect("store opens");
        let policy = PolicyConfig::for_workspace(&display(&workspace), 1)
            .journal_root(&display(&root.join("store")));
        let provider: Arc<dyn Provider> = Arc::new(ScriptedProvider::new(Script::new(vec![
            ScriptedTurn::text("nothing to do"),
        ])));
        let config = LoopConfig {
            provider_id: "test-scripted".to_string(),
            model_id: "test-model".to_string(),
            interactive: false,
            ui_available: false,
            mode: PermissionMode::NonInteractive,
            ..LoopConfig::default()
        };
        let runner = TurnRunner::new(
            store.clone(),
            provider,
            pet_tools::test_registry(&workspace),
            policy,
            Arc::new(ProcessVerifier::new()),
            config,
        );
        let identity = Identity::new(
            "profile:late",
            "instance:late",
            1,
            "backend:local-harness",
            SESSION,
            "branch:main",
        )
        .with_turn("turn:late");
        Fixture {
            root,
            store,
            runner,
            identity,
        }
    }

    fn cleanup(self) {
        drop(self.store);
        let _ = std::fs::remove_dir_all(&self.root);
    }

    fn accept(&self, identity: &Identity, payload: &Value, label: &str) -> AcceptanceReceipt {
        let submission_id = format!("submission:{label}");
        let dedup = DedupKey::from_identity(identity, &submission_id);
        match self
            .store
            .accept_submission(&dedup, payload, &format!("receipt:{label}"), None)
            .expect("accept")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        }
    }

    /// Runs one turn to its terminal state, so a late result has somewhere to be audited.
    async fn closed_turn(&self) {
        let payload = json!({"text": "finish quickly", "verification": Value::Null});
        let receipt = self.accept(&self.identity, &payload, "late-1");
        let request = TurnRequest {
            identity: self.identity.clone(),
            submission_id: "submission:late-1".to_string(),
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: "finish quickly".to_string(),
            verification: None,
            attachments: Vec::new(),
        };
        let control = TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(pet_loop::NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        };
        let report = self
            .runner
            .run_turn(request, control)
            .await
            .expect("the turn runs");
        assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    }

    fn late_rows(&self, branch: &str) -> Vec<EventEnvelope> {
        self.store
            .read_all_events(SESSION, branch)
            .expect("read events")
            .into_iter()
            .filter(|event| {
                event.category == Category::ToolResult && event.payload["lateNotice"] == json!(true)
            })
            .collect()
    }
}

/// The identity of a late delivery is the operation it is about, not the wall clock: a retry
/// that crosses a millisecond boundary must answer with the row it already wrote.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_late_result_retried_across_a_millisecond_is_one_durable_fact() {
    let fixture = Fixture::new("retry");
    fixture.closed_turn().await;

    let first = fixture
        .runner
        .record_late_result(
            &fixture.identity,
            "operation:late-1",
            Outcome::OutcomeUnknown,
            "the effect was observed after the turn ended",
        )
        .expect("the first late result is recorded");

    // Cross a real millisecond boundary: the old identifier embedded the clock, so a retry
    // here minted a second id for the same fact.
    let started = pet_kernel::time::now_epoch_millis();
    while pet_kernel::time::now_epoch_millis() == started {
        std::hint::spin_loop();
    }

    let second = fixture
        .runner
        .record_late_result(
            &fixture.identity,
            "operation:late-1",
            Outcome::OutcomeUnknown,
            "the effect was observed after the turn ended",
        )
        .expect("a retry of the same delivery succeeds");
    assert_eq!(
        second.event_id, first.event_id,
        "a retry must answer with the row it already wrote, not a second one"
    );
    assert!(
        second.watermark.published_at == first.watermark.published_at,
        "the retry does not republish the fact: {first:?} vs {second:?}"
    );

    let rows = fixture.late_rows("branch:main");
    assert_eq!(
        rows.len(),
        1,
        "one delivery is one audit row: {:?}",
        rows.iter().map(|row| &row.event_id).collect::<Vec<_>>()
    );
    assert_eq!(rows[0].payload["operationId"], json!("operation:late-1"));
    assert_eq!(rows[0].payload["pairState"], json!("audit_only"));

    let canonical = fixture
        .store
        .canonical_history(SESSION, "branch:main", 0)
        .expect("canonical history");
    assert_eq!(
        canonical
            .events
            .iter()
            .filter(|event| event.event_id == first.event_id)
            .count(),
        1,
        "the fact appears once in replay"
    );
    fixture.cleanup();
}

/// The log is append-only: a second delivery that states a different outcome for the same
/// operation is a conflict, not an update.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_late_result_that_contradicts_the_recorded_fact_is_refused() {
    let fixture = Fixture::new("conflict");
    fixture.closed_turn().await;

    fixture
        .runner
        .record_late_result(
            &fixture.identity,
            "operation:late-2",
            Outcome::OutcomeUnknown,
            "the effect was observed after the turn ended",
        )
        .expect("first delivery");

    let error = fixture
        .runner
        .record_late_result(
            &fixture.identity,
            "operation:late-2",
            Outcome::Succeeded,
            "a different claim about the same operation",
        )
        .expect_err("a contradicting delivery must be refused");
    assert!(
        format!("{error}").contains("operation:late-2"),
        "the refusal names the operation: {error}"
    );
    let rows = fixture.late_rows("branch:main");
    assert_eq!(rows.len(), 1, "the first recorded fact stands");
    assert_eq!(rows[0].payload["outcome"], json!("outcome_unknown"));
    fixture.cleanup();
}

/// A late result is filed in the turn's own branch. An identity that names another branch —
/// or another operation than the one it labels — must not write anywhere.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_late_result_outside_the_turns_scope_is_refused() {
    let fixture = Fixture::new("scope");
    fixture.closed_turn().await;

    let mut wrong_branch = fixture.identity.clone();
    wrong_branch.branch_id = "branch:elsewhere".to_string();
    let error = fixture
        .runner
        .record_late_result(
            &wrong_branch,
            "operation:late-3",
            Outcome::OutcomeUnknown,
            "filed in the wrong branch",
        )
        .expect_err("a branch that does not own the turn cannot audit its result");
    assert!(
        format!("{error}").contains("branch:elsewhere") || format!("{error}").contains("turn:late"),
        "the refusal names the scope: {error}"
    );

    let mut wrong_operation = fixture.identity.clone();
    wrong_operation.operation_id = Some("operation:other".to_string());
    let error = fixture
        .runner
        .record_late_result(
            &wrong_operation,
            "operation:late-3",
            Outcome::OutcomeUnknown,
            "labelled with another operation",
        )
        .expect_err("the identity must name the operation it writes for");
    assert!(
        format!("{error}").contains("operation:other")
            || format!("{error}").contains("operation:late-3"),
        "the refusal names both operations: {error}"
    );

    assert!(
        fixture.late_rows("branch:main").is_empty(),
        "a refused delivery writes nothing"
    );
    assert!(
        fixture.late_rows("branch:elsewhere").is_empty(),
        "nothing is filed in a branch that does not own the turn"
    );
    fixture.cleanup();
}

/// The plain entry point still answers with its own row, and does not publish a second time.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_plain_entry_point_answers_with_its_own_row_only() {
    let fixture = Fixture::new("plain");
    fixture.closed_turn().await;
    let row = fixture
        .runner
        .record_late_result(
            &fixture.identity,
            "operation:late-5",
            Outcome::OutcomeUnknown,
            "recorded through the plain entry point",
        )
        .expect("recorded");
    assert!(
        row.watermark.published_at.is_some(),
        "the returned row is published"
    );
    let again = fixture
        .runner
        .record_late_result(
            &fixture.identity,
            "operation:late-5",
            Outcome::OutcomeUnknown,
            "recorded through the plain entry point",
        )
        .expect("a repeat answers");
    assert_eq!(again.event_id, row.event_id);
    assert_eq!(again.watermark.published_at, row.watermark.published_at);
    fixture.cleanup();
}

/// A late result for a turn that never closed is still refused (the precondition the audit
/// trail rests on).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_late_result_for_a_live_turn_is_refused() {
    let fixture = Fixture::new("live");
    let live = fixture.identity.clone().with_turn("turn:not-started");
    let error = fixture
        .runner
        .record_late_result(
            &live,
            "operation:late-6",
            Outcome::Succeeded,
            "should be refused",
        )
        .expect_err("must refuse");
    assert!(format!("{error}").contains("turn:not-started"), "{error}");
    assert!(fixture.late_rows("branch:main").is_empty());
    fixture.cleanup();
}

/// Publishing the late fact also publishes whatever else was durable and unpublished on the
/// branch. Those rows belong to their own producers, so they are handed to the caller in log
/// order instead of being dropped on the floor by a publish nobody watched.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_late_result_publish_hands_the_whole_batch_to_its_caller() {
    let fixture = Fixture::new("batch");
    fixture.closed_turn().await;

    let before = fixture
        .store
        .high_watermark(SESSION, "branch:main")
        .expect("watermark");

    // A fact another producer appended but has not published: the late result's publish
    // step is what makes it visible.
    let foreign_id = "event:foreign-branch-fact".to_string();
    let written = fixture
        .store
        .append_events(vec![NewEvent::new(
            foreign_id.clone(),
            Category::Branch,
            &fixture.identity,
            json!({
                "kind": "background_ended",
                "taskId": "bg-late",
                "revision": 1,
                "program": "worker",
                "status": "completed",
                "exitCode": 0,
                "stopReason": null,
                "stdoutRef": null,
                "stderrRef": null,
            }),
        )])
        .expect("the foreign row is durable");
    assert!(
        written[0].watermark.published_at.is_none(),
        "the fixture needs an unpublished row"
    );

    let seen: Arc<std::sync::Mutex<Vec<EventEnvelope>>> =
        Arc::new(std::sync::Mutex::new(Vec::new()));
    let recorder = Arc::clone(&seen);
    let (own, published) = fixture
        .runner
        .record_late_result_published(
            &fixture.identity,
            "operation:late-4",
            Outcome::OutcomeUnknown,
            "the effect was observed after the turn ended",
            &move |event: &EventEnvelope| {
                recorder.lock().expect("recorded").push(event.clone());
            },
        )
        .expect("the late result is recorded and published");

    let recorded = seen.lock().expect("recorded").clone();
    let recorded_ids: Vec<String> = recorded
        .iter()
        .map(|event| event.event_id.clone())
        .collect();
    assert_eq!(
        recorded_ids,
        vec![foreign_id.clone(), own.event_id.clone()],
        "every row this publish made visible is handed over, in log order"
    );
    assert_eq!(
        published
            .iter()
            .map(|event| event.event_id.clone())
            .collect::<Vec<_>>(),
        recorded_ids,
        "the returned batch is the broadcast, not a subset of it"
    );
    assert!(
        published
            .iter()
            .all(|event| event.watermark.published_at.is_some()),
        "the batch only states rows that are published"
    );

    // Replay agrees with the live stream from the subscription's own starting point.
    let replay: Vec<String> = fixture
        .store
        .canonical_history(SESSION, "branch:main", 0)
        .expect("canonical history")
        .events
        .iter()
        .filter(|event| event.sequence > before)
        .map(|event| event.event_id.clone())
        .collect();
    assert_eq!(replay, recorded_ids, "live order equals replay order");
    let mut unique = recorded_ids.clone();
    unique.sort();
    unique.dedup();
    assert_eq!(
        unique.len(),
        recorded_ids.len(),
        "no row is announced twice"
    );
    fixture.cleanup();
}

struct RecordingFanout {
    events: Arc<Mutex<Vec<EventEnvelope>>>,
}

impl Fanout for RecordingFanout {
    fn display(&self, _update: DisplayFanout) {}

    fn durable(&self, event: &EventEnvelope) {
        self.events.lock().expect("recorded").push(event.clone());
    }

    fn diagnostic(&self, _identity: &Identity, _kind: &str, _note: &str) {}

    fn request_approval<'a>(
        &'a self,
        _request: ApprovalFanoutRequest,
    ) -> pet_kernel::ports::BoxFut<'a, ApprovalFanoutReply> {
        Box::pin(async move { panic!("this probe never asks for approval") })
    }
}

/// The production task-service sink for a late result reaches the harness fanout with the
/// whole published batch, matches replay order, and a repeat delivery neither duplicates the
/// row nor re-announces it.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_tasks_service_late_result_sink_fans_the_whole_batch_out_once() {
    let root = temp_root("prod-sink");
    let workspace = root.join("workspace");
    let harness =
        Harness::open(HarnessConfig::new(root.join("store"), &workspace)).expect("harness opens");
    let recorded: Arc<Mutex<Vec<EventEnvelope>>> = Arc::new(Mutex::new(Vec::new()));
    harness.attach_fanout(Arc::new(RecordingFanout {
        events: Arc::clone(&recorded),
    }));
    let store = harness.store().clone();
    let identity = harness.instance_identity().with_turn("turn:late-prod");
    let policy = PolicyConfig::for_workspace(&display(&workspace), 1)
        .journal_root(&display(&root.join("store")));
    let provider: Arc<dyn Provider> = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("nothing to do"),
    ])));
    let config = LoopConfig {
        provider_id: "test-scripted".to_string(),
        model_id: "test-model".to_string(),
        interactive: false,
        ui_available: false,
        mode: PermissionMode::NonInteractive,
        ..LoopConfig::default()
    };
    let runner = TurnRunner::new(
        store.clone(),
        provider,
        pet_tools::test_registry(&workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        config,
    );
    let payload = json!({"text": "finish quickly", "verification": Value::Null});
    let dedup = DedupKey::from_identity(&identity, "submission:prod-late");
    let receipt = match store
        .accept_submission(&dedup, &payload, "receipt:prod-late", None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
    };
    let request = TurnRequest {
        identity: identity.clone(),
        submission_id: "submission:prod-late".to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: "finish quickly".to_string(),
        verification: None,
        attachments: Vec::new(),
    };
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    runner
        .run_turn(request, control)
        .await
        .expect("the turn runs");
    let before = store
        .high_watermark(&identity.session_id, &identity.branch_id)
        .expect("watermark");
    let foreign_id = "event:foreign-prod-late".to_string();
    let written = store
        .append_events(vec![NewEvent::new(
            foreign_id.clone(),
            Category::Branch,
            &identity,
            json!({
                "kind": "background_ended",
                "taskId": "bg-prod-late",
                "revision": 1,
                "program": "worker",
                "status": "completed",
                "exitCode": 0,
                "stopReason": null,
                "stdoutRef": null,
                "stderrRef": null,
            }),
        )])
        .expect("foreign row");
    assert!(written[0].watermark.published_at.is_none());

    let tasks = harness.tasks();
    let (own, batch) = tasks
        .record_late_result_published(
            &runner,
            &identity,
            "operation:late-prod",
            Outcome::OutcomeUnknown,
            "observed after the turn closed",
        )
        .expect("production sink records and publishes");
    let recorded_ids: Vec<String> = recorded
        .lock()
        .expect("recorded")
        .iter()
        .map(|event| event.event_id.clone())
        .collect();
    assert_eq!(
        recorded_ids,
        vec![foreign_id.clone(), own.event_id.clone()],
        "the whole batch reaches the real fanout in log order"
    );
    assert_eq!(
        batch
            .iter()
            .map(|event| event.event_id.clone())
            .collect::<Vec<_>>(),
        recorded_ids,
        "the returned batch equals what was fanned out"
    );
    let replay: Vec<String> = store
        .canonical_history(&identity.session_id, &identity.branch_id, 0)
        .expect("canonical history")
        .events
        .iter()
        .filter(|event| event.sequence > before)
        .map(|event| event.event_id.clone())
        .collect();
    assert_eq!(
        replay, recorded_ids,
        "live fanout equals replay from the subscription point"
    );

    let (again, again_batch) = tasks
        .record_late_result_published(
            &runner,
            &identity,
            "operation:late-prod",
            Outcome::OutcomeUnknown,
            "observed after the turn closed",
        )
        .expect("a repeat delivery is idempotent");
    assert_eq!(again.event_id, own.event_id);
    assert!(
        again_batch.is_empty(),
        "an already published fact is not announced a second time"
    );
    assert_eq!(
        recorded.lock().expect("recorded").len(),
        recorded_ids.len(),
        "no duplicate fanout on retry"
    );
    let contradiction = tasks
        .record_late_result_published(
            &runner,
            &identity,
            "operation:late-prod",
            Outcome::Succeeded,
            "a contradicting claim about the same operation",
        )
        .expect_err("a contradicting claim is refused");
    assert!(format!("{contradiction}").contains("operation:late-prod"));
    assert_eq!(
        recorded.lock().expect("recorded").len(),
        recorded_ids.len(),
        "a refused claim publishes nothing"
    );
    drop(runner);
    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}
