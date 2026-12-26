//! Child task provenance (`origin`) survives spawn, queueing, durable read and resume.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_harness::config_service::{ConfigService, LiveState, PatchReply, PatchRequest};
use pet_harness::tasks::{
    durable_child, ChildIdentity, ChildPhase, ChildPlan, ChildRunContext, ChildRunOutcome,
    ChildRunner, ChildSpawnFacts, DurableParent, ParentScope, ResultKind, SpawnRequest, TaskBudget,
    TaskConfig, TaskControlBridge, TaskError, TaskOrigin, TaskService, TaskWiring,
    VerificationState, WorkspaceMode,
};
use pet_kernel::ports::BoxFut;
use pet_kernel::CancelToken;
use pet_store::tasks::EvaluatorBinding;
use pet_store::{Store, StoreOptions, TaskChildRow};
use pet_tools::tasks::{TaskControl, TaskResumeCall, TaskSpawnCall};

const TURN: &str = "turn:origin";
const SESSION: &str = "session:parent";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-task-origin-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn open_store(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root.join("store"),
        "profile:task-origin",
        "instance:task-origin",
        1,
    ))
    .expect("store opens")
}

fn connections_document() -> Value {
    json!({
        "connections": [{
            "connectionId": "conn:main",
            "label": "main",
            "protocol": "openai_chat",
            "baseUrl": "https://main.example.invalid/v1",
            "credentialRef": "provider/main",
            "models": [{"id": "main-model", "facts": {
                "contextWindow": {"value": 131072, "source": "user"},
                "maxOutputTokens": {"value": 8192, "source": "user"},
                "toolCalling": {"state": "supported", "source": "user"}
            }}],
        }],
        "assistantModelRef": {"connectionId": "conn:main", "modelId": "main-model"},
        "sessionModelRefs": {},
        "fishSchool": {"enabled": true},
    })
}

fn seed_connections(store: &Store) {
    std::env::set_var(
        pet_harness::provider_factory::credential_env_name("conn:main"),
        "test-key-for-task-origin",
    );
    let service = ConfigService::new(store.clone());
    let current = service
        .get(ConfigService::CONNECTIONS)
        .expect("read connections")
        .map(|row| row.revision);
    let reply = service
        .patch(
            PatchRequest {
                namespace: ConfigService::CONNECTIONS.to_string(),
                expected_revision: current,
                patch: connections_document(),
                mutation_id: format!(
                    "mutation:task-origin-{}",
                    pet_kernel::time::now_epoch_millis()
                ),
            },
            &LiveState::idle(),
        )
        .expect("seed patch runs");
    assert!(matches!(reply, PatchReply::Committed(_)));
}

fn scope(root: &Path) -> ParentScope {
    ParentScope::turn(TURN, SESSION, root.join("workspace"), 32)
}

fn request(task: &str, origin: TaskOrigin) -> SpawnRequest {
    SpawnRequest {
        task: task.to_string(),
        workspace_mode: WorkspaceMode::ReadOnly,
        allowed_paths: Vec::new(),
        budget: TaskBudget::requests(2),
        deadline_ms: None,
        role_id: None,
        detach: false,
        origin,
    }
}

fn outcome(summary: &str) -> ChildRunOutcome {
    ChildRunOutcome {
        kind: ResultKind::Committed,
        summary: summary.to_string(),
        changed_paths: Vec::new(),
        artifact_refs: Vec::new(),
        verification_state: VerificationState::Unverified,
    }
}

struct EchoRunner;

struct EchoPlan;

impl ChildPlan for EchoPlan {
    fn identity(&self) -> Option<ChildIdentity> {
        Some(ChildIdentity {
            provider: "conn:main".to_string(),
            model_id: "main-model".to_string(),
            connection_id: None,
            protocol: None,
        })
    }

    fn into_run(
        self: Box<Self>,
        ctx: ChildRunContext,
        _cancel: CancelToken,
    ) -> BoxFut<'static, ChildRunOutcome> {
        let result = outcome(&ctx.instruction);
        Box::pin(async move { result })
    }
}

impl ChildRunner for EchoRunner {
    fn run(&self, ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        let result = outcome(&ctx.instruction);
        Box::pin(async move { result })
    }

    fn pin(&self, _facts: &ChildSpawnFacts) -> Result<Option<Box<dyn ChildPlan>>, TaskError> {
        Ok(Some(Box::new(EchoPlan)))
    }
}

fn service(
    root: &Path,
    store: &Store,
    cap: usize,
    runner: Arc<dyn ChildRunner>,
) -> Arc<TaskService> {
    TaskService::new(TaskConfig::new(cap), runner, root.join("tasks")).with_store(store.clone())
}

async fn wait_phase(tasks: &Arc<TaskService>, task_id: &str, want: ChildPhase) {
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        if tasks
            .child(task_id)
            .is_some_and(|child| child.phase == want)
        {
            return;
        }
        assert!(
            Instant::now() < deadline,
            "task {task_id} never reached {want:?}: {:?}",
            tasks.child(task_id).map(|child| child.phase)
        );
        tokio::task::yield_now().await;
        tokio::time::sleep(Duration::from_millis(2)).await;
    }
}

async fn wait_summary(tasks: &Arc<TaskService>, task_id: &str, want: &str) {
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        if tasks.read(task_id).map(|result| result.summary).as_deref() == Some(want) {
            return;
        }
        assert!(
            Instant::now() < deadline,
            "task {task_id} never reported {want:?}: {:?}",
            tasks.read(task_id).map(|result| result.summary)
        );
        tokio::task::yield_now().await;
        tokio::time::sleep(Duration::from_millis(2)).await;
    }
}

fn durable_row(store: &Store, task_id: &str) -> TaskChildRow {
    store
        .task_children(TURN)
        .expect("children read")
        .into_iter()
        .find(|row| row.task_id == task_id)
        .expect("the durable child row")
}

fn listed_origin(tasks: &TaskService, task_id: &str) -> Value {
    let tree = tasks.tree(TURN);
    tree["children"]
        .as_array()
        .expect("children")
        .iter()
        .find(|child| child["taskId"] == json!(task_id))
        .expect("the child is listed")["origin"]
        .clone()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn model_task_spawn_records_model_task_spawn_in_receipt_row_and_views() {
    let root = temp_root("model");
    std::env::set_var(
        pet_harness::provider_factory::credential_env_name("conn:main"),
        "test-key-for-task-origin",
    );
    let store = open_store(&root);
    seed_connections(&store);
    let service = service(&root, &store, 4, Arc::new(EchoRunner));
    service
        .begin_turn(TURN, root.join("workspace"), Some(32))
        .expect("parent ledger");
    let parent = scope(&root);

    // Direct service spawn: the structured receipt itself carries the origin.
    let receipt = service
        .spawn(&parent, request("整理待办", TaskOrigin::ModelTaskSpawn))
        .await
        .expect("spawned");
    assert_eq!(receipt.origin, TaskOrigin::ModelTaskSpawn);
    assert_eq!(
        durable_row(&store, &receipt.task_id).origin.as_deref(),
        Some("model_task_spawn")
    );
    assert_eq!(
        listed_origin(&service, &receipt.task_id),
        json!("model_task_spawn")
    );
    assert_eq!(
        service.child_view(&receipt.task_id).expect("view")["origin"],
        json!("model_task_spawn")
    );

    // The model-facing task.spawn path through the bridge defaults to the same origin.
    let bridge = TaskControlBridge::new(Arc::clone(&service), TaskWiring::default());
    let reply = TaskControl::spawn(
        &bridge,
        TaskSpawnCall {
            parent_turn_id: TURN.to_string(),
            parent_session_id: SESSION.to_string(),
            workspace_root: pet_kernel::paths::display_path(&root.join("workspace")),
            task: "整理待办".to_string(),
            workspace_mode: "read_only".to_string(),
            allowed_paths: Vec::new(),
            model_requests: 2,
            wall_clock_ms: None,
            tool_seconds: None,
            deadline_ms: None,
            role_id: None,
            detach: false,
        },
    )
    .await
    .expect("bridge spawn");
    assert_eq!(
        durable_row(&store, &reply.task_id).origin.as_deref(),
        Some("model_task_spawn")
    );
    wait_summary(&service, &reply.task_id, "整理待办").await;
    let read = TaskControl::read(&bridge, &reply.task_id).expect("model task.read");
    assert_eq!(read["origin"], json!("model_task_spawn"), "{read}");

    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn goals_evaluator_spawn_is_not_mislabeled_as_model_task_spawn() {
    let root = temp_root("goals-evaluator");
    let store = open_store(&root);
    seed_connections(&store);
    let service = service(&root, &store, 4, Arc::new(EchoRunner));
    let parent = scope(&root);
    let mut evaluator_request = request("judge the criterion", TaskOrigin::ModelTaskSpawn);
    evaluator_request.role_id = Some("reviewer".to_string());
    let receipt = service
        .spawn_evaluator(
            &parent,
            evaluator_request,
            EvaluatorBinding {
                task_id: String::new(),
                parent_turn_id: TURN.to_string(),
                goal_id: "goal:origin".to_string(),
                goal_revision: 1,
                criterion_revision: 1,
                workspace_digest: "sha256:subject".to_string(),
                artifact_refs: Vec::new(),
            },
        )
        .await
        .expect("evaluator spawns");
    assert_eq!(receipt.origin, TaskOrigin::GoalsEvaluator);
    assert_eq!(
        durable_row(&store, &receipt.task_id).origin.as_deref(),
        Some("goals_evaluator")
    );
    assert_eq!(
        listed_origin(&service, &receipt.task_id),
        json!("goals_evaluator")
    );
    assert_eq!(
        service.child_view(&receipt.task_id).expect("view")["origin"],
        json!("goals_evaluator")
    );
    wait_phase(&service, &receipt.task_id, ChildPhase::Settled).await;
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn resume_keeps_the_original_origin() {
    let root = temp_root("resume");
    let store = open_store(&root);
    seed_connections(&store);
    let service = service(&root, &store, 4, Arc::new(EchoRunner));
    service
        .begin_turn(TURN, root.join("workspace"), Some(32))
        .expect("parent ledger");
    let parent = scope(&root);
    let receipt = service
        .spawn(&parent, request("first-run", TaskOrigin::AutoReviewer))
        .await
        .expect("spawned");
    assert_eq!(receipt.origin, TaskOrigin::AutoReviewer);
    wait_summary(&service, &receipt.task_id, "first-run").await;
    assert_eq!(
        durable_row(&store, &receipt.task_id).origin.as_deref(),
        Some("auto_reviewer")
    );

    let bridge = TaskControlBridge::new(Arc::clone(&service), TaskWiring::default());
    let resumed = bridge
        .resume(TaskResumeCall {
            parent_turn_id: TURN.to_string(),
            parent_session_id: SESSION.to_string(),
            task_id: receipt.task_id.clone(),
            prompt: "second-run".to_string(),
        })
        .await
        .expect("resume accepted");
    assert_eq!(resumed.status, "running");
    wait_summary(&service, &receipt.task_id, "second-run").await;
    assert_eq!(
        durable_row(&store, &receipt.task_id).origin.as_deref(),
        Some("auto_reviewer"),
        "a resume must keep the child's original origin"
    );
    assert_eq!(
        listed_origin(&service, &receipt.task_id),
        json!("auto_reviewer")
    );
    assert_eq!(
        service.child_view(&receipt.task_id).expect("view")["origin"],
        json!("auto_reviewer")
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_queued_child_keeps_origin_on_receipt_row_and_views() {
    let root = temp_root("queued");
    let store = open_store(&root);
    seed_connections(&store);
    let gate = Arc::new(tokio::sync::Semaphore::new(0));
    let started = Arc::new(AtomicUsize::new(0));
    let runner: Arc<dyn ChildRunner> = Arc::new(HoldRunner {
        gate: Arc::clone(&gate),
        started: Arc::clone(&started),
    });
    let service = service(&root, &store, 1, runner);
    let parent = scope(&root);

    let first = service
        .spawn(&parent, request("holding", TaskOrigin::ModelTaskSpawn))
        .await
        .expect("first spawns");
    wait_phase(&service, &first.task_id, ChildPhase::Running).await;
    let deadline = Instant::now() + Duration::from_secs(5);
    while started.load(Ordering::SeqCst) < 1 {
        assert!(Instant::now() < deadline, "first child never started");
        tokio::time::sleep(Duration::from_millis(2)).await;
    }

    let queued = service
        .spawn(&parent, request("waiting", TaskOrigin::AutoReviewer))
        .await
        .expect("second is queued");
    assert_eq!(queued.status, "queued");
    assert_eq!(queued.origin, TaskOrigin::AutoReviewer);
    wait_phase(&service, &queued.task_id, ChildPhase::Queued).await;
    assert_eq!(
        durable_row(&store, &queued.task_id).origin.as_deref(),
        Some("auto_reviewer"),
        "origin is written with the queued row, not only at admission"
    );
    assert_eq!(
        listed_origin(&service, &queued.task_id),
        json!("auto_reviewer")
    );
    assert_eq!(
        service.child_view(&queued.task_id).expect("view")["origin"],
        json!("auto_reviewer")
    );

    gate.add_permits(2);
    wait_phase(&service, &queued.task_id, ChildPhase::Settled).await;
    assert_eq!(
        durable_row(&store, &queued.task_id).origin.as_deref(),
        Some("auto_reviewer")
    );
    let _ = std::fs::remove_dir_all(&root);
}

struct HoldRunner {
    gate: Arc<tokio::sync::Semaphore>,
    started: Arc<AtomicUsize>,
}

struct HoldPlan {
    gate: Arc<tokio::sync::Semaphore>,
    started: Arc<AtomicUsize>,
}

impl ChildPlan for HoldPlan {
    fn identity(&self) -> Option<ChildIdentity> {
        Some(ChildIdentity {
            provider: "conn:main".to_string(),
            model_id: "main-model".to_string(),
            connection_id: None,
            protocol: None,
        })
    }

    fn into_run(
        self: Box<Self>,
        _ctx: ChildRunContext,
        cancel: CancelToken,
    ) -> BoxFut<'static, ChildRunOutcome> {
        Box::pin(async move {
            self.started.fetch_add(1, Ordering::SeqCst);
            let held = tokio::select! {
                biased;
                _ = cancel.cancelled() => true,
                permit = self.gate.acquire_owned() => {
                    let acquired = permit.is_ok();
                    !acquired
                }
            };
            if held {
                ChildRunOutcome::cancelled("cancelled while held")
            } else {
                outcome("released")
            }
        })
    }
}

impl ChildRunner for HoldRunner {
    fn run(&self, _ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async { outcome("immediate") })
    }

    fn pin(&self, _facts: &ChildSpawnFacts) -> Result<Option<Box<dyn ChildPlan>>, TaskError> {
        Ok(Some(Box::new(HoldPlan {
            gate: Arc::clone(&self.gate),
            started: Arc::clone(&self.started),
        })))
    }
}

#[test]
fn origin_values_round_trip_and_missing_or_unknown_reads_unknown() {
    for origin in TaskOrigin::ALL {
        assert_eq!(TaskOrigin::parse(Some(origin.as_str())), *origin);
    }
    assert_eq!(TaskOrigin::parse(None), TaskOrigin::Unknown);
    assert_eq!(TaskOrigin::parse(Some("")), TaskOrigin::Unknown);
    assert_eq!(
        TaskOrigin::parse(Some("some_future_value")),
        TaskOrigin::Unknown
    );
    assert_eq!(SpawnRequest::default().origin, TaskOrigin::ModelTaskSpawn);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_durable_row_without_origin_reads_unknown() {
    let root = temp_root("legacy");
    let store = open_store(&root);
    let task_id = "task:legacy-origin".to_string();
    store
        .task_record_spawn(TaskChildRow {
            task_id: task_id.clone(),
            parent_turn_id: TURN.to_string(),
            parent_session_id: SESSION.to_string(),
            child_session_id: format!("{SESSION}::legacy"),
            workspace_mode: "read_only".to_string(),
            allowed_paths: Vec::new(),
            reserved_requests: 1,
            state: "settled".to_string(),
            created_at: "2026-11-18T00:00:00.000Z".to_string(),
            updated_at: "2026-11-18T00:00:00.000Z".to_string(),
            role_id: Some("reviewer".to_string()),
            role_name: Some("Reviewer".to_string()),
            role_kind: Some("reviewer".to_string()),
            role_model_connection_id: None,
            role_model_id: None,
            model_provider: None,
            model_connection_id: None,
            model_id: None,
            model_protocol: None,
            config_revision: None,
            brief: None,
            exec_snapshot: None,
            detached: false,
            wall_clock_ms: None,
            tool_time_ms: None,
            origin: None,
        })
        .expect("legacy row written");
    let parent = DurableParent {
        turn_id: TURN,
        session_id: SESSION,
    };
    let view = durable_child(&store, &parent, &task_id)
        .expect("durable read")
        .expect("row exists");
    assert_eq!(view["origin"], json!("unknown"));
    let tasks = service(&root, &store, 2, Arc::new(EchoRunner));
    let list = tasks.tree(TURN);
    assert_eq!(list["childrenSource"], json!("durable"), "{list}");
    assert_eq!(list["children"][0]["origin"], json!("unknown"), "{list}");
    let _ = std::fs::remove_dir_all(&root);
}
