//! Round-2 regression coverage for service republish notification and model list scope reads.
//!
//! Both cases use the real store, service and tool bridge. The publish/refusal windows are
//! driven by failpoint seams rather than sleeps.

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::Value;

use pet_harness::tasks::{
    ChildRunOutcome, ChildRunner, ParentScope, ResultKind, SpawnRequest, TaskBudget, TaskConfig,
    TaskService, VerificationState, WorkspaceMode,
};
use pet_harness::tasks::{TaskControlBridge, TaskWiring};
use pet_kernel::event::EventEnvelope;
use pet_kernel::failpoint;
use pet_kernel::ports::{BoxFut, Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};
use pet_store::{Store, StoreOptions};
use pet_tools::tasks::{TaskControl, TaskList};

const PROFILE: &str = "profile:astra-r2";
const INSTANCE: &str = "instance:astra-r2";
const SESSION: &str = "session:parent";
const BRANCH: &str = "branch:main";
const TURN: &str = "turn:parent";

static TEST_LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-astra-r2-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

struct Gate {
    started: tokio::sync::Semaphore,
    release: tokio::sync::Semaphore,
    outcome: Mutex<Option<ChildRunOutcome>>,
}

impl Gate {
    fn new() -> Arc<Gate> {
        Arc::new(Gate {
            started: tokio::sync::Semaphore::new(0),
            release: tokio::sync::Semaphore::new(0),
            outcome: Mutex::new(None),
        })
    }

    fn finish(&self, outcome: ChildRunOutcome) {
        *self.outcome.lock().expect("outcome") = Some(outcome);
        self.release.add_permits(1);
    }
}

struct TestRunner {
    gate: Arc<Gate>,
}

impl ChildRunner for TestRunner {
    fn run(
        &self,
        _ctx: pet_harness::tasks::ChildRunContext,
        cancel: CancelToken,
    ) -> BoxFut<'_, ChildRunOutcome> {
        let gate = Arc::clone(&self.gate);
        Box::pin(async move {
            gate.started.add_permits(1);
            tokio::select! {
                biased;
                _ = cancel.cancelled() => ChildRunOutcome {
                    kind: ResultKind::Cancelled,
                    summary: "cancelled".to_string(),
                    changed_paths: Vec::new(),
                    artifact_refs: Vec::new(),
                    verification_state: VerificationState::Unverified,
                },
                permit = gate.release.acquire() => {
                    permit.ok();
                    gate.outcome
                        .lock()
                        .expect("outcome")
                        .take()
                        .unwrap_or_else(|| ChildRunOutcome::failed("no outcome was set"))
                }
            }
        })
    }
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

fn identity() -> Identity {
    Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn(TURN)
}

fn open_store(root: &Path) -> Store {
    Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).expect("store opens")
}

struct Fixture {
    root: PathBuf,
    store: Store,
    service: Arc<TaskService>,
    gate: Arc<Gate>,
}

impl Fixture {
    fn new(label: &str) -> Fixture {
        let root = temp_root(label);
        let store = open_store(&root);
        store
            .record_turn_start(&identity(), TURN, None)
            .expect("turn recorded");
        let gate = Gate::new();
        let runner: Arc<dyn ChildRunner> = Arc::new(TestRunner {
            gate: Arc::clone(&gate),
        });
        let service = TaskService::new(TaskConfig::new(1), runner, root.join("tasks"))
            .with_store(store.clone());
        Fixture {
            root,
            store,
            service,
            gate,
        }
    }

    fn spawn_request(task: &str) -> SpawnRequest {
        SpawnRequest {
            task: task.to_string(),
            workspace_mode: WorkspaceMode::ReadOnly,
            allowed_paths: Vec::new(),
            budget: TaskBudget::requests(2),
            deadline_ms: None,
            role_id: None,
            detach: false,
            origin: Default::default(),
        }
    }

    async fn spawn(&self, task: &str) -> String {
        let parent = ParentScope::turn(TURN, SESSION, self.root.join("workspace"), 16);
        let receipt = self
            .service
            .spawn(&parent, Self::spawn_request(task))
            .await
            .expect("child spawns");
        self.gate
            .started
            .acquire()
            .await
            .expect("child started")
            .forget();
        receipt.task_id
    }

    fn cleanup(self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

fn trigger_name(task_id: &str) -> String {
    format!("refuse_result_publish_{}", task_id.replace([':', '-'], "_"))
}

fn refuse_result_publish(root: &Path, task_id: &str) -> rusqlite::Connection {
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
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

fn raw_connection(fixture: &Fixture) -> rusqlite::Connection {
    rusqlite::Connection::open(pet_store::schema::db_path(&fixture.root.join("store")))
        .expect("raw connection")
}

async fn model_list(fixture: &Fixture) -> Value {
    let bridge: Arc<dyn TaskControl> = Arc::new(TaskControlBridge::new(
        Arc::clone(&fixture.service),
        TaskWiring::default(),
    ));
    let tool = TaskList::new(bridge);
    let ctx = ToolContext {
        identity: identity().with_operation("operation:model-list"),
        workspace_root: fixture.root.join("workspace"),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    };
    let prepared = tool.prepare(&serde_json::json!({}), &ctx).expect("prepare");
    let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
    serde_json::from_slice(&execution.output.expect("list output")).expect("list json")
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn republish_notifies_from_the_published_batch_when_the_follow_up_read_fails() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new("republish-read-fault");
    let task = fixture.spawn("job").await;
    let raw = refuse_result_publish(&fixture.root, &task);

    let (tx, rx) = std::sync::mpsc::channel::<EventEnvelope>();
    fixture
        .service
        .set_published_notifier(Arc::new(move |event: &EventEnvelope| {
            let _ = tx.send(event.clone());
        }));

    let refused = failpoint::arm("tasks.settlement.after_publish_attempt");
    fixture.gate.finish(committed("settled while unpublished"));
    assert!(
        refused.wait_hit(Duration::from_secs(10)),
        "the service attempted the first publish and observed the refusal"
    );
    assert_eq!(
        fixture.store.task_children(TURN).expect("children")[0].state,
        "pending_publication"
    );
    assert!(fixture.service.settlement_failure(&task).is_some());

    drop_publish_trigger(&raw, &task);
    drop(raw);
    let republish = failpoint::arm("tasks.settlement.after_republish");
    let memory = failpoint::arm("tasks.settlement.after_memory_update");
    refused.release();
    drop(refused);

    assert!(
        republish.wait_hit(Duration::from_secs(10)),
        "the automatic retry published the committed lane"
    );
    let raw = raw_connection(&fixture);
    raw.execute_batch("ALTER TABLE events RENAME TO events_unavailable;")
        .expect("make the post-publish read fail");
    republish.release();
    drop(republish);

    let received = rx.recv_timeout(Duration::from_secs(5));
    raw.execute_batch("ALTER TABLE events_unavailable RENAME TO events;")
        .expect("restore events");
    drop(raw);
    let event =
        received.expect("the published task result is notified without a post-publish read");
    assert_eq!(event.payload["kind"], "task_result");
    assert_eq!(event.payload["taskId"], task.as_str());
    assert!(
        event.watermark.published_at.is_some(),
        "the notified event is the published row"
    );

    assert!(
        memory.wait_hit(Duration::from_secs(10)),
        "memory finishes after the publication step"
    );
    memory.release();
    drop(memory);
    assert!(fixture
        .service
        .child(&task)
        .is_some_and(|child| child.phase.is_terminal()));
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn model_list_clears_unproven_results_on_scope_read_failure_and_recovers() {
    let _serial = TEST_LOCK.lock().await;
    let fixture = Fixture::new("list-scope-read-fault");
    let task = fixture.spawn("job").await;
    let memory = failpoint::arm("tasks.settlement.after_memory_update");
    fixture.gate.finish(committed("visible child result"));
    assert!(
        memory.wait_hit(Duration::from_secs(10)),
        "the child's live slot finished settling"
    );
    memory.release();
    drop(memory);

    let healthy = model_list(&fixture).await;
    assert_eq!(healthy["readFailed"], false, "{healthy}");
    assert!(healthy["readFailureReason"].is_null(), "{healthy}");
    assert_eq!(healthy["children"][0]["taskId"], task.as_str(), "{healthy}");
    assert_eq!(
        healthy["children"][0]["result"]["summary"], "visible child result",
        "{healthy}"
    );

    let raw = raw_connection(&fixture);
    raw.execute_batch("ALTER TABLE events RENAME TO events_unavailable;")
        .expect("make the scope read fail");
    let failed = model_list(&fixture).await;
    raw.execute_batch("ALTER TABLE events_unavailable RENAME TO events;")
        .expect("restore events");
    drop(raw);
    assert_eq!(failed["readFailed"], true, "{failed}");
    assert!(
        failed["readFailureReason"]
            .as_str()
            .is_some_and(|reason| !reason.trim().is_empty()),
        "{failed}"
    );
    assert!(
        failed["children"][0]["result"].is_null(),
        "a result not proven by the current scope must not be shown: {failed}"
    );
    assert!(failed["childrenUsage"].is_null(), "{failed}");

    let recovered = model_list(&fixture).await;
    assert_eq!(recovered["readFailed"], false, "{recovered}");
    assert!(recovered["readFailureReason"].is_null(), "{recovered}");
    assert_eq!(
        recovered["children"][0]["result"]["summary"], "visible child result",
        "the visible result is restored after the scope read recovers: {recovered}"
    );
    fixture.cleanup();
}
