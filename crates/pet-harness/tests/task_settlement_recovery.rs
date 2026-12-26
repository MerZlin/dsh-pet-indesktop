//! Settlement recovery, generation ownership, and pending-publication visibility.
//!
//! Each case injects a real fault at a durable boundary (a SQLite trigger refusing only the
//! lane publication, or a seam between the committed terminal phase and the refund) and drives
//! the real task service, store and async inputs against it.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::json;

use pet_harness::async_inputs::AsyncInputs;
use pet_harness::output_blob::StoreOutputBlob;
use pet_harness::tasks::service::MergeReadiness;
use pet_harness::tasks::{
    ChildIdentity, ChildPlan, ChildRunContext, ChildRunOutcome, ChildRunner, ChildSpawnFacts,
    ParentScope, ResultKind, SpawnRequest, TaskBudget, TaskConfig, TaskError, TaskService,
    VerificationState, WorkspaceMode,
};
use pet_kernel::event::EventEnvelope;
use pet_kernel::failpoint;
use pet_kernel::ports::{
    AsyncInputSource, AsyncWaitReadiness, AsyncWaitSelector, BoxFut, ChildResultSource,
    ChildTurnScope,
};
use pet_kernel::{CancelToken, Identity};
use pet_store::{Activation, ConfigPatchRequest, Store, StoreOptions, TaskChildRow, TaskResultRow};
use pet_tools::background::BackgroundProcesses;

static TEST_LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

const SESSION: &str = "session:parent";
const BRANCH: &str = "branch:main";
const TURN: &str = "turn:parent";
const PROFILE: &str = "profile:task-reg";

struct ChildControl {
    started: tokio::sync::Semaphore,
    release: tokio::sync::Semaphore,
    outcome: Mutex<Option<ChildRunOutcome>>,
    contexts: Mutex<Vec<ChildRunContext>>,
}

impl Default for ChildControl {
    fn default() -> ChildControl {
        ChildControl {
            started: tokio::sync::Semaphore::new(0),
            release: tokio::sync::Semaphore::new(0),
            outcome: Mutex::new(None),
            contexts: Mutex::new(Vec::new()),
        }
    }
}

#[derive(Default)]
struct ControlledInner {
    controls: Mutex<HashMap<String, Arc<ChildControl>>>,
    charge_on_start: bool,
}

#[derive(Clone, Default)]
struct ControlledRunner {
    inner: Arc<ControlledInner>,
}

struct ControlledPlan {
    runner: ControlledRunner,
}

impl ControlledRunner {
    fn charging() -> ControlledRunner {
        ControlledRunner {
            inner: Arc::new(ControlledInner {
                controls: Mutex::new(HashMap::new()),
                charge_on_start: true,
            }),
        }
    }

    fn control(&self, task_id: &str) -> Arc<ChildControl> {
        self.inner
            .controls
            .lock()
            .expect("controls")
            .entry(task_id.to_string())
            .or_insert_with(|| Arc::new(ChildControl::default()))
            .clone()
    }

    fn finish(&self, task_id: &str, outcome: ChildRunOutcome) {
        let control = self.control(task_id);
        *control.outcome.lock().expect("outcome") = Some(outcome);
        control.release.add_permits(1);
    }

    fn contexts(&self, task_id: &str) -> Vec<ChildRunContext> {
        self.control(task_id)
            .contexts
            .lock()
            .expect("contexts")
            .clone()
    }
}

async fn controlled_run(
    charge: bool,
    control: Arc<ChildControl>,
    ctx: ChildRunContext,
    cancel: CancelToken,
) -> ChildRunOutcome {
    control.contexts.lock().expect("contexts").push(ctx.clone());
    if charge {
        ctx.pool
            .lock()
            .expect("budget pool")
            .charge(&ctx.task_id)
            .expect("the run charges its shared pool");
    }
    control.started.add_permits(1);
    let released = async {
        if let Ok(permit) = control.release.acquire().await {
            permit.forget();
        }
    };
    tokio::select! {
        _ = released => control
            .outcome
            .lock()
            .expect("outcome")
            .take()
            .unwrap_or_else(|| ChildRunOutcome::failed("no test outcome was set")),
        _ = cancel.cancelled() => ChildRunOutcome::cancelled("cancelled while running"),
    }
}

impl ChildRunner for ControlledRunner {
    fn run(&self, ctx: ChildRunContext, cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        let control = self.control(&ctx.task_id);
        let charge = self.inner.charge_on_start;
        Box::pin(controlled_run(charge, control, ctx, cancel))
    }

    fn pin(&self, _facts: &ChildSpawnFacts) -> Result<Option<Box<dyn ChildPlan>>, TaskError> {
        Ok(Some(Box::new(ControlledPlan {
            runner: self.clone(),
        })))
    }
}

impl ChildPlan for ControlledPlan {
    fn identity(&self) -> Option<ChildIdentity> {
        Some(ChildIdentity {
            provider: "test-controlled".to_string(),
            model_id: "test-controlled-model".to_string(),
            connection_id: None,
            protocol: None,
        })
    }

    fn into_run(
        self: Box<Self>,
        ctx: ChildRunContext,
        cancel: CancelToken,
    ) -> BoxFut<'static, ChildRunOutcome> {
        let control = self.runner.control(&ctx.task_id);
        let charge = self.runner.inner.charge_on_start;
        Box::pin(controlled_run(charge, control, ctx, cancel))
    }
}

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    tasks: Arc<TaskService>,
    background: Arc<BackgroundProcesses>,
    inputs: Arc<AsyncInputs>,
    runner: Arc<ControlledRunner>,
    identity: Identity,
    recorded: Arc<Mutex<Vec<EventEnvelope>>>,
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-task-settle-reg-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn open_store(root: &Path, label: &str) -> Store {
    Store::open(StoreOptions::new(
        root.join(format!("store-{label}")),
        PROFILE,
        "instance:task-reg",
        1,
    ))
    .expect("store opens")
}

fn parent_identity() -> Identity {
    Identity::new(
        PROFILE,
        "instance:task-reg",
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn(TURN)
}

fn committed(summary: &str) -> ChildRunOutcome {
    ChildRunOutcome {
        kind: ResultKind::Committed,
        summary: summary.to_string(),
        changed_paths: Vec::new(),
        artifact_refs: Vec::new(),
        verification_state: VerificationState::Unverified,
    }
}

async fn wait_until(mut done: impl FnMut() -> bool, label: &str) {
    let deadline = Instant::now() + Duration::from_secs(10);
    while Instant::now() < deadline {
        if done() {
            return;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    panic!("timed out waiting for {label}");
}

impl Fixture {
    fn new(label: &str, max_children: usize, charging: bool) -> Fixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        let store = open_store(&root, label);
        let identity = parent_identity();
        store
            .record_turn_start(&identity, TURN, None)
            .expect("parent turn recorded");
        let runner = if charging {
            Arc::new(ControlledRunner::charging())
        } else {
            Arc::new(ControlledRunner::default())
        };
        let tasks = TaskService::new(
            TaskConfig::new(max_children),
            Arc::clone(&runner) as Arc<dyn ChildRunner>,
            root.join("tasks"),
        )
        .with_store(store.clone());
        let recorded = Arc::new(Mutex::new(Vec::new()));
        let sink = Arc::clone(&recorded);
        tasks.set_published_notifier(Arc::new(move |event: &EventEnvelope| {
            sink.lock().expect("recorded").push(event.clone());
        }));
        let background = Arc::new(BackgroundProcesses::new());
        background.set_output_blob(Arc::new(StoreOutputBlob(store.clone())));
        background.set_journal(Arc::new(
            pet_harness::background_journal::StoreBackgroundJournal::new(store.clone()),
        ));
        let inputs = Arc::new(AsyncInputs::new(
            store.clone(),
            Arc::clone(&tasks),
            Arc::clone(&background),
        ));
        Fixture {
            root,
            workspace,
            store,
            tasks,
            background,
            inputs,
            runner,
            identity,
            recorded,
        }
    }

    fn enable_resume_snapshot(&self) {
        let document = json!({
            "assistantModelRef": {"connectionId": "conn:test", "modelId": "test-controlled-model"},
            "connections": [{
                "connectionId": "conn:test",
                "label": "test",
                "protocol": "openai_chat",
                "baseUrl": "http://127.0.0.1:1/v1",
                "models": [{
                    "id": "test-controlled-model",
                    "facts": {
                        "contextWindow": {"value": 131072, "source": "user"},
                        "maxOutputTokens": {"value": 8192, "source": "user"}
                    }
                }]
            }]
        });
        self.store
            .config_patch(ConfigPatchRequest {
                namespace: pet_harness::config_service::CONNECTIONS_NAMESPACE.to_string(),
                expected_revision: None,
                document: document.clone(),
                fingerprint: document,
                mutation_id: "mutation:task-settle-reg".to_string(),
                activation: Activation::Applied,
            })
            .expect("connections snapshot written");
    }

    fn scope(&self) -> ChildTurnScope {
        ChildTurnScope {
            session_id: SESSION.to_string(),
            branch_id: BRANCH.to_string(),
            turn_id: TURN.to_string(),
        }
    }

    async fn spawn(&self, instruction: &str, requests: u64) -> String {
        let parent = ParentScope::turn(TURN, SESSION, &self.workspace, 16);
        self.tasks
            .spawn(
                &parent,
                SpawnRequest {
                    task: instruction.to_string(),
                    workspace_mode: WorkspaceMode::ReadOnly,
                    allowed_paths: Vec::new(),
                    budget: TaskBudget::requests(requests),
                    deadline_ms: None,
                    role_id: None,
                    detach: false,
                    origin: Default::default(),
                },
            )
            .await
            .expect("child spawns")
            .task_id
    }
}

fn trigger_name(task_id: &str) -> String {
    format!("refuse_result_publish_{}", task_id.replace([':', '-'], "_"))
}

fn refuse_result_publish(root: &Path, label: &str, task_id: &str) -> rusqlite::Connection {
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(
        &root.join(format!("store-{label}")),
    ))
    .expect("raw connection");
    raw.execute_batch(&format!(
        "CREATE TRIGGER {} BEFORE UPDATE OF published_at ON events \
         WHEN OLD.published_at IS NULL AND NEW.published_at IS NOT NULL \
           AND json_extract(NEW.envelope, '$.payload.kind') = 'task_result' \
           AND json_extract(NEW.envelope, '$.payload.taskId') = '{task_id}' \
         BEGIN SELECT RAISE(ABORT, 'result publish refused'); END;",
        trigger_name(task_id)
    ))
    .expect("trigger installed");
    raw
}

fn drop_publish_trigger(raw: &rusqlite::Connection, task_id: &str) {
    raw.execute_batch(&format!("DROP TRIGGER {}", trigger_name(task_id)))
        .expect("trigger removed");
}

fn task_result_event(store: &Store, task_id: &str) -> Option<EventEnvelope> {
    store
        .read_all_events(SESSION, BRANCH)
        .expect("branch events")
        .into_iter()
        .find(|event| {
            event.payload.get("kind").and_then(|value| value.as_str()) == Some("task_result")
                && event.payload.get("taskId").and_then(|value| value.as_str()) == Some(task_id)
        })
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn committed_settlement_recovers_from_publish_refusal_and_admits_the_queue_once() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new("retry", 1, false);
    let first = fixture.spawn("first job", 5).await;
    let second = fixture.spawn("second job", 4).await;
    wait_until(
        || !fixture.runner.contexts(&first).is_empty(),
        "the first child is running",
    )
    .await;
    assert_eq!(
        fixture.tasks.child(&second).map(|child| child.phase),
        Some(pet_harness::tasks::ChildPhase::Queued),
        "the second child waits for the only slot"
    );

    let raw = refuse_result_publish(&fixture.root, "retry", &first);
    fixture.runner.finish(&first, committed("first done"));
    wait_until(
        || fixture.tasks.settlement_failure(&first).is_some(),
        "the committed settlement reports its refused publish",
    )
    .await;

    // The Store transaction committed; only the lane publication is pending.
    let rows = fixture.store.task_children(TURN).expect("children");
    let row = rows.iter().find(|row| row.task_id == first).expect("row");
    assert_eq!(row.state, "pending_publication", "{row:?}");
    let results = fixture.store.task_results(TURN).expect("results");
    assert_eq!(results.len(), 1);
    assert_eq!(results[0].summary, "first done");
    let lane = task_result_event(&fixture.store, &first).expect("lane event");
    assert!(lane.watermark.published_at.is_none());
    assert!(
        fixture
            .tasks
            .child(&first)
            .is_some_and(|child| !child.phase.is_terminal()),
        "memory keeps the child non-terminal until the lane is published"
    );
    let ledger = fixture.tasks.ledger(TURN).expect("ledger");
    assert!(ledger.child_reserved(&first) > 0, "{ledger:?}");
    assert!(fixture.store.task_live_ids().contains(&first));
    assert!(
        fixture
            .recorded
            .lock()
            .expect("recorded")
            .iter()
            .all(|event| event.payload.get("taskId").and_then(|v| v.as_str()) != Some(&first)),
        "a refused publication notifies nothing"
    );
    assert_eq!(
        fixture.runner.contexts(&second).len(),
        0,
        "the queued child is not admitted until publication succeeds"
    );

    drop_publish_trigger(&raw, &first);
    drop(raw);
    wait_until(
        || {
            fixture
                .tasks
                .child(&first)
                .is_some_and(|child| child.phase.is_terminal())
                && !fixture.runner.contexts(&second).is_empty()
        },
        "the retry publishes the lane, finishes memory and starts the queue",
    )
    .await;

    let ledger = fixture.tasks.ledger(TURN).expect("ledger");
    assert_eq!(ledger.child_reserved(&first), 0);
    assert!(!fixture.store.task_live_ids().contains(&first));
    assert_eq!(
        fixture.tasks.read(&first).map(|result| result.summary),
        Some("first done".to_string())
    );
    let lane = task_result_event(&fixture.store, &first).expect("lane event");
    assert!(lane.watermark.published_at.is_some());
    let delivered = fixture
        .recorded
        .lock()
        .expect("recorded")
        .iter()
        .filter(|event| {
            event.payload.get("kind").and_then(|v| v.as_str()) == Some("task_result")
                && event.payload.get("taskId").and_then(|v| v.as_str()) == Some(&first)
        })
        .count();
    assert_eq!(
        delivered, 1,
        "the repair publishes and notifies exactly once"
    );
    assert_eq!(fixture.store.task_results(TURN).expect("results").len(), 1);
    assert_eq!(
        fixture
            .tasks
            .events(TURN)
            .into_iter()
            .filter(|event| {
                matches!(event.kind, pet_harness::tasks::TaskEventKind::Result)
                    && event.task_id == first
            })
            .count(),
        1,
        "the in-memory result line is added once"
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn another_publisher_winning_still_finishes_memory_once() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new("other-publisher", 1, false);
    let task = fixture.spawn("job", 4).await;
    wait_until(
        || !fixture.runner.contexts(&task).is_empty(),
        "the child is running",
    )
    .await;
    let raw = refuse_result_publish(&fixture.root, "other-publisher", &task);
    let seam = failpoint::arm("tasks.settlement.after_committed_record_found");
    fixture
        .runner
        .finish(&task, committed("published elsewhere"));
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "the service recognised the committed settlement before repairing publication"
    );
    let lane = task_result_event(&fixture.store, &task).expect("lane event");
    assert!(lane.watermark.published_at.is_none());

    drop_publish_trigger(&raw, &task);
    drop(raw);
    fixture
        .store
        .publish_through(SESSION, BRANCH, lane.sequence)
        .expect("another publisher makes the lane visible");
    assert!(task_result_event(&fixture.store, &task)
        .expect("lane event")
        .watermark
        .published_at
        .is_some());
    seam.release();

    wait_until(
        || {
            fixture
                .tasks
                .child(&task)
                .is_some_and(|child| child.phase.is_terminal())
        },
        "memory finishes after another publisher wins",
    )
    .await;
    assert_eq!(
        fixture.tasks.read(&task).map(|result| result.summary),
        Some("published elsewhere".to_string())
    );
    let ledger = fixture.tasks.ledger(TURN).expect("ledger");
    assert_eq!(ledger.child_reserved(&task), 0);
    assert!(!fixture.store.task_live_ids().contains(&task));
    assert_eq!(
        fixture
            .tasks
            .events(TURN)
            .into_iter()
            .filter(|event| {
                matches!(event.kind, pet_harness::tasks::TaskEventKind::Result)
                    && event.task_id == task
            })
            .count(),
        1,
        "the local tail is added exactly once"
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn restart_republishes_a_committed_unpublished_result_lane() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new("restart", 1, false);
    let task = fixture.spawn("job", 4).await;
    wait_until(
        || !fixture.runner.contexts(&task).is_empty(),
        "the child is running",
    )
    .await;
    let raw = refuse_result_publish(&fixture.root, "restart", &task);
    fixture.runner.finish(&task, committed("survives restart"));
    wait_until(
        || fixture.tasks.settlement_failure(&task).is_some(),
        "the settlement committed but its publish was refused",
    )
    .await;
    let root = fixture.root.clone();
    let label = "restart";
    drop(fixture.inputs);
    drop(fixture.tasks);
    drop(fixture.background);
    drop(fixture.store);
    drop(fixture.runner);
    drop(fixture.identity);
    drop(fixture.recorded);
    drop(fixture.workspace);
    drop_publish_trigger(&raw, &task);
    drop(raw);

    let store = open_store(&root, label);
    assert_eq!(store.instance_epoch(), 2, "reopening is a new instance");
    let tasks = TaskService::new(
        TaskConfig::new(1),
        Arc::new(ControlledRunner::default()),
        root.join("tasks"),
    )
    .with_store(store.clone());
    let report = tasks
        .reconcile_after_restart_checked()
        .expect("startup repair succeeds");
    assert!(report.unknown.is_empty(), "{report:?}");
    assert!(report.not_started.is_empty(), "{report:?}");
    let rows = store.task_children(TURN).expect("children");
    let row = rows.iter().find(|row| row.task_id == task).expect("row");
    assert_eq!(row.state, "settled", "{row:?}");
    let event = task_result_event(&store, &task).expect("lane event");
    assert!(
        event.watermark.published_at.is_some(),
        "startup republishes the committed lane"
    );
    assert_eq!(
        event.identity.instance_epoch, 1,
        "republishing keeps the identity that wrote the durable lane"
    );
    let visible = store
        .task_result_in_scope(SESSION, BRANCH, &task, 1)
        .expect("visible read");
    assert_eq!(
        visible.map(|row| row.summary),
        Some("survives restart".to_string())
    );
    assert!(store.task_live_ids().is_empty());
    let _ = store;
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn old_generation_refund_cannot_release_the_new_generations_reservation_or_liveness() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new("generation", 1, true);
    fixture.enable_resume_snapshot();
    let task = fixture.spawn("first generation", 5).await;
    wait_until(
        || !fixture.runner.contexts(&task).is_empty(),
        "the first generation charged its pool",
    )
    .await;
    let seam = failpoint::arm("tasks.settlement.after_phase_before_refund");
    fixture.runner.finish(&task, committed("first done"));
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "the old generation exposed its terminal phase and paused before refund"
    );

    let tasks = Arc::clone(&fixture.tasks);
    let task_id = task.clone();
    let resume = tokio::spawn(async move {
        tasks
            .resume_child(TURN, SESSION, &task_id, "continue with generation two")
            .await
    });
    tokio::task::yield_now().await;
    seam.release();
    let resumed = resume
        .await
        .expect("resume task joins")
        .expect("the settled child resumes");
    assert_eq!(resumed.status, "running");
    wait_until(
        || fixture.runner.contexts(&task).len() >= 2,
        "the second generation is running",
    )
    .await;

    assert_eq!(
        fixture.store.task_generation(&task).expect("generation"),
        Some(2)
    );
    assert!(
        fixture.store.task_live_ids().contains(&task),
        "the running second generation is still the process' live work"
    );
    let ledger = fixture.tasks.ledger(TURN).expect("ledger");
    assert_eq!(
        ledger.child_reserved(&task),
        4,
        "the new generation's five-request reservation keeps the one request it charged: {ledger:?}"
    );
    assert_eq!(ledger.child_spent(&task), 2, "{ledger:?}");
    assert_eq!(
        fixture.tasks.child(&task).map(|child| child.phase),
        Some(pet_harness::tasks::ChildPhase::Running)
    );

    fixture.runner.finish(&task, committed("second done"));
    wait_until(
        || {
            fixture
                .tasks
                .child(&task)
                .is_some_and(|child| child.phase.is_terminal())
        },
        "the second generation settles",
    )
    .await;
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn committed_unpublished_settlement_is_pending_for_wait_join_and_merge() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new("pending-publication", 1, false);
    let task = fixture.spawn("job", 4).await;
    wait_until(
        || !fixture.runner.contexts(&task).is_empty(),
        "the child is running",
    )
    .await;
    let raw = refuse_result_publish(&fixture.root, "pending-publication", &task);
    fixture
        .runner
        .finish(&task, committed("settled while unpublished"));
    wait_until(
        || fixture.tasks.settlement_failure(&task).is_some(),
        "the settlement committed while its publish is refused",
    )
    .await;

    let scope = fixture.scope();
    let wait_any = fixture
        .inputs
        .wait(
            &fixture.identity,
            AsyncWaitSelector::Any,
            Duration::from_millis(120),
            CancelToken::new(),
        )
        .await;
    assert!(
        matches!(wait_any, AsyncWaitReadiness::Timeout),
        "wait(any) may not report Idle while the result lane is unpublished: {wait_any:?}"
    );
    let wait_id = fixture
        .inputs
        .wait(
            &fixture.identity,
            AsyncWaitSelector::Id(task.clone()),
            Duration::from_millis(120),
            CancelToken::new(),
        )
        .await;
    assert!(
        matches!(wait_id, AsyncWaitReadiness::Timeout),
        "wait(id) may not report a settled child with no visible result: {wait_id:?}"
    );
    assert_eq!(
        ChildResultSource::still_running(&*fixture.inputs, &scope),
        1,
        "close still owes the unpublished child"
    );
    let pending = ChildResultSource::pending_children(&*fixture.inputs, &scope);
    assert!(
        pending
            .iter()
            .any(|child| child.task_id == task && child.phase == "pending_publication"),
        "{pending:?}"
    );
    match fixture
        .tasks
        .merge_readiness(&fixture.identity)
        .expect("merge readiness")
    {
        MergeReadiness::Pending { running } => {
            assert!(running.contains(&task), "{running:?}");
        }
        other => panic!("pending publication must keep merge waiting: {other:?}"),
    }

    let inputs = Arc::clone(&fixture.inputs);
    let identity = fixture.identity.clone();
    let waiter = tokio::spawn(async move {
        inputs
            .wait(
                &identity,
                AsyncWaitSelector::Any,
                Duration::from_secs(10),
                CancelToken::new(),
            )
            .await
    });
    wait_until(
        || fixture.inputs.wait_ready_count() >= 1,
        "the long wait is suspended on the pending publication",
    )
    .await;
    drop_publish_trigger(&raw, &task);
    drop(raw);
    let readiness = tokio::time::timeout(Duration::from_secs(10), waiter)
        .await
        .expect("the wait wakes when the lane publishes")
        .expect("wait task joins");
    let item = match readiness {
        AsyncWaitReadiness::Item(item) => item,
        other => panic!("wait(any) must receive the published result, not {other:?}"),
    };
    assert_eq!(item.task_id, task);
    assert_eq!(item.summary, "settled while unpublished");
    let receipt = item.receipt.expect("the result owes a receipt");
    AsyncInputSource::accepted(&*fixture.inputs, &scope, &[receipt]);
    assert!(
        ChildResultSource::still_running(&*fixture.inputs, &scope) == 0,
        "after publication the child no longer holds the close"
    );
    assert!(
        ChildResultSource::adopted_for_turn(&*fixture.inputs, &scope).is_none(),
        "the accepted receipt is not delivered a second time"
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[allow(dead_code)]
fn _assert_row_shape(_: TaskChildRow, _: TaskResultRow) {}
