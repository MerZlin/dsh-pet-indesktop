//! Astra P1-5: an internal evaluator must not be resumed between its result and the parent's
//! read.
//!
//! `wait_evaluator` identifies a reviewer by **task id**, and `TaskService::read` answers with the
//! slot's *current* result. A second run admitted on the same id — `task.resume` from the same
//! conversation — clears that result and writes a new one at the next generation, so a parent
//! still holding the first generation's completion notice would read whatever the second run
//! says, and the review binding would judge the request with an answer to a different question.
//!
//! What this file pins:
//!
//! 1. with the first generation's result recorded and **no** waiter read yet, the production
//!    `task.resume` seam (`TaskControlBridge` → `TaskService::resume_child`, the same function
//!    `HarnessTaskPort::resume` calls) refuses an evaluator child: no second run starts, the run
//!    generation does not move, and the parent's own wait still consumes the first generation's
//!    `CONTINUE`;
//! 2. a child whose role merely *is named* `reviewer` is an ordinary child (`evaluator_materials`
//!    is `None`) and keeps its resume: the refusal is about the internal evaluator flag, not about
//!    the role id.
//!
//! Everything runs against a real store and the real task service; the runner is a double only in
//! the sense every task test in this crate uses one — it answers at once with the instruction it
//! was handed, so the generation a settlement writes is the production one.

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_harness::config_service::{ConfigService, LiveState, PatchReply, PatchRequest};
use pet_harness::tasks::{
    ChildIdentity, ChildPhase, ChildPlan, ChildRunContext, ChildRunOutcome, ChildRunner,
    ChildSpawnFacts, ParentScope, ResultKind, SpawnRequest, TaskBudget, TaskConfig,
    TaskControlBridge, TaskError, TaskService, TaskWiring, VerificationState, WorkspaceMode,
};
use pet_kernel::ports::BoxFut;
use pet_kernel::CancelToken;
use pet_store::tasks::EvaluatorBinding;
use pet_store::{Store, StoreOptions};
use pet_tools::tasks::{TaskControl, TaskResumeCall};

// ---------------------------------------------------------------------------
// fixture: a store, the real service, a runner that answers immediately
// ---------------------------------------------------------------------------

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-evaluator-resume-{label}-{}-{}",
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
        "profile:evaluator-resume",
        "instance:evaluator-resume",
        1,
    ))
    .expect("store opens")
}

fn workspace(root: &Path) -> PathBuf {
    root.join("workspace")
}

/// The directory a reviewer role needs: one connection whose model declares the facts a child's
/// execution snapshot needs, and the `reviewer` role pointing at it.
fn reviewer_directory() -> Value {
    json!({
        "connections": [{
            "connectionId": "conn:work",
            "label": "reviewer connection",
            "protocol": "anthropic_messages",
            "baseUrl": "http://127.0.0.1:9/v1",
            "credentialRef": "provider/work",
            "models": [{"id": "review-model", "facts": {
                "contextWindow": {"value": 16384, "source": "user"},
                "maxOutputTokens": {"value": 2048, "source": "user"},
                "toolCalling": {"state": "supported", "source": "user"}
            }}],
        }],
        "assistantModelRef": {"connectionId": "conn:work", "modelId": "review-model"},
        "sessionModelRefs": {},
        "fishSchool": {"enabled": true, "roles": [{
            "roleId": "reviewer",
            "name": "reviewer",
            "kind": "reviewer",
            "modelRef": {"connectionId": "conn:work", "modelId": "review-model"},
            "enabled": true,
            "instructions": "review independently",
        }]},
    })
}

fn seed_connections(store: &Store, document: Value) {
    std::env::set_var(
        pet_harness::provider_factory::credential_env_name("conn:work"),
        "test-key-for-an-evaluator",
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
                patch: document,
                mutation_id: format!(
                    "mutation:evaluator-resume-{}",
                    pet_kernel::time::now_epoch_millis()
                ),
            },
            &LiveState::idle(),
        )
        .expect("the seed patch runs");
    assert!(
        matches!(reply, PatchReply::Committed(_)),
        "the reviewer directory must land"
    );
}

fn answered(instruction: &str) -> ChildRunOutcome {
    ChildRunOutcome {
        kind: ResultKind::Committed,
        summary: instruction.to_string(),
        changed_paths: Vec::new(),
        artifact_refs: Vec::new(),
        verification_state: VerificationState::Unverified,
    }
}

/// A child runner that answers at once with its instruction as the summary.
///
/// The summary is the generation marker the test reads back ("CONTINUE" for the first run,
/// "DONE" for a second one), so a run that must not happen is visible in the parent's own result
/// instead of only in a counter.
#[derive(Default)]
struct AnswerRunner {
    started: Arc<Mutex<Vec<String>>>,
}

impl AnswerRunner {
    fn new() -> Arc<AnswerRunner> {
        Arc::new(AnswerRunner::default())
    }

    fn started(&self) -> Vec<String> {
        self.started.lock().expect("started").clone()
    }
}

struct AnswerPlan {
    started: Arc<Mutex<Vec<String>>>,
}

impl ChildRunner for AnswerRunner {
    fn run(&self, ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        self.started
            .lock()
            .expect("started")
            .push(ctx.instruction.clone());
        let outcome = answered(&ctx.instruction);
        Box::pin(async move { outcome })
    }

    fn pin(&self, _facts: &ChildSpawnFacts) -> Result<Option<Box<dyn ChildPlan>>, TaskError> {
        Ok(Some(Box::new(AnswerPlan {
            started: Arc::clone(&self.started),
        })))
    }
}

impl ChildPlan for AnswerPlan {
    fn identity(&self) -> Option<ChildIdentity> {
        Some(ChildIdentity {
            provider: "test-provider".to_string(),
            model_id: "review-model".to_string(),
            connection_id: Some("conn:work".to_string()),
            protocol: Some("anthropic_messages".to_string()),
        })
    }

    fn into_run(
        self: Box<Self>,
        ctx: ChildRunContext,
        _cancel: CancelToken,
    ) -> BoxFut<'static, ChildRunOutcome> {
        self.started
            .lock()
            .expect("started")
            .push(ctx.instruction.clone());
        let outcome = answered(&ctx.instruction);
        Box::pin(async move { outcome })
    }
}

fn service(root: &Path, store: &Store, cap: usize) -> (Arc<TaskService>, Arc<AnswerRunner>) {
    let runner = AnswerRunner::new();
    let child_runner: Arc<dyn ChildRunner> = Arc::clone(&runner) as Arc<dyn ChildRunner>;
    let service = TaskService::new(TaskConfig::new(cap), child_runner, root.join("tasks"))
        .with_store(store.clone());
    (service, runner)
}

// ---------------------------------------------------------------------------
// bounded waits: the slot's own state, never a fixed sleep
// ---------------------------------------------------------------------------

async fn wait_phase(tasks: &Arc<TaskService>, task_id: &str, want: ChildPhase) {
    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        if let Some(child) = tasks.child(task_id) {
            if child.phase == want {
                return;
            }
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

/// Wait until the service's **current** result for the child says `want`.
async fn wait_summary(tasks: &Arc<TaskService>, task_id: &str, want: &str) {
    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        let summary = tasks.read(task_id).map(|result| result.summary);
        if summary.as_deref() == Some(want) {
            return;
        }
        assert!(
            Instant::now() < deadline,
            "task {task_id} never reported `{want}`: {summary:?}"
        );
        tokio::task::yield_now().await;
        tokio::time::sleep(Duration::from_millis(2)).await;
    }
}

/// Wait until the durable row carries the generation the slot says it does.
async fn wait_generation(store: &Store, task_id: &str, want: u64) {
    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        let generation = store.task_generation(task_id).ok().flatten();
        if generation == Some(want) {
            return;
        }
        assert!(
            Instant::now() < deadline,
            "task {task_id} never reached generation {want}: {generation:?}"
        );
        tokio::task::yield_now().await;
        tokio::time::sleep(Duration::from_millis(2)).await;
    }
}

fn resume_call(task_id: &str, prompt: &str) -> TaskResumeCall {
    TaskResumeCall {
        parent_turn_id: "turn:review".to_string(),
        parent_session_id: "session:parent".to_string(),
        task_id: task_id.to_string(),
        prompt: prompt.to_string(),
    }
}

fn evaluator_binding() -> EvaluatorBinding {
    EvaluatorBinding {
        task_id: String::new(),
        parent_turn_id: "turn:review".to_string(),
        goal_id: "goal:resume".to_string(),
        goal_revision: 1,
        criterion_revision: 1,
        workspace_digest: "sha256:subject".to_string(),
        artifact_refs: vec!["report.txt".to_string()],
    }
}

fn reviewer_request(instruction: &str) -> SpawnRequest {
    SpawnRequest {
        task: instruction.to_string(),
        workspace_mode: WorkspaceMode::ReadOnly,
        allowed_paths: vec!["report.txt".to_string()],
        budget: TaskBudget::requests(2),
        deadline_ms: None,
        role_id: Some("reviewer".to_string()),
        detach: false,
        origin: Default::default(),
    }
}

// ---------------------------------------------------------------------------
// 1. the internal evaluator: refused, and the first generation survives
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn an_internal_evaluator_cannot_be_resumed_before_its_first_result_is_read() {
    let root = temp_root("evaluator");
    let store = open_store(&root);
    seed_connections(&store, reviewer_directory());
    let (tasks, runner) = service(&root, &store, 2);
    let parent = ParentScope::turn("turn:review", "session:parent", workspace(&root), 32);

    let receipt = tasks
        .spawn_evaluator(&parent, reviewer_request("CONTINUE"), evaluator_binding())
        .await
        .expect("the first generation starts");
    let task_id = receipt.task_id.clone();

    // The barrier the finding names: the first generation's result is recorded and **nothing has
    // read it yet** — `wait_evaluator` is deliberately not called before the resume below.
    wait_phase(&tasks, &task_id, ChildPhase::Settled).await;
    wait_summary(&tasks, &task_id, "CONTINUE").await;
    wait_generation(&store, &task_id, 1).await;

    let bridge = TaskControlBridge::new(Arc::clone(&tasks), TaskWiring::default());
    let refused = bridge
        .resume(resume_call(&task_id, "DONE"))
        .await
        .expect_err("an internal evaluator must not be resumed through task.resume");
    assert!(
        refused.contains("evaluator"),
        "the refusal must say what it refused, not just that it refused: {refused}"
    );

    // A refused resume is not a queued one: no second generation ran, and the record did not move.
    assert_eq!(
        runner.started(),
        vec!["CONTINUE".to_string()],
        "a second generation must not be started for an evaluator"
    );
    wait_generation(&store, &task_id, 1).await;

    // The original waiter — the one that was waiting before the resume attempt — consumes the
    // first generation's verdict, and only that.
    let result = tasks
        .wait_evaluator(&task_id)
        .await
        .expect("the first generation's result is recorded");
    assert_eq!(result.summary, "CONTINUE");
    assert_eq!(
        result.result_revision, 1,
        "the parent's answer belongs to the first generation"
    );

    // The review binding still names the same child and is still waiting for its settlement.
    let bindings = store
        .task_evaluator_bindings("turn:review")
        .expect("the bindings are readable");
    assert_eq!(bindings.len(), 1, "one review, one binding: {bindings:?}");
    assert_eq!(bindings[0].task_id, task_id);
    assert_eq!(bindings[0].state, "pending");
    assert_eq!(store.task_generation(&task_id).unwrap(), Some(1));
}

// ---------------------------------------------------------------------------
// 2. a role child merely named `reviewer` is not an evaluator
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_reviewer_role_child_that_is_not_an_evaluator_keeps_its_resume() {
    let root = temp_root("role-child");
    let store = open_store(&root);
    seed_connections(&store, reviewer_directory());
    let (tasks, runner) = service(&root, &store, 2);
    let parent = ParentScope::turn("turn:review", "session:parent", workspace(&root), 32);

    let receipt = tasks
        .spawn(&parent, reviewer_request("first"))
        .await
        .expect("an ordinary child of the reviewer role starts");
    let task_id = receipt.task_id.clone();
    wait_phase(&tasks, &task_id, ChildPhase::Settled).await;
    wait_summary(&tasks, &task_id, "first").await;
    wait_generation(&store, &task_id, 1).await;

    let bridge = TaskControlBridge::new(Arc::clone(&tasks), TaskWiring::default());
    let resumed = bridge
        .resume(resume_call(&task_id, "second"))
        .await
        .expect("a role child that is not an evaluator is resumable");
    assert_eq!(resumed.status, "running", "{resumed:?}");
    assert_eq!(
        resumed.child_session_id, receipt.child_session_id,
        "a resume continues the same child session"
    );

    wait_summary(&tasks, &task_id, "second").await;
    wait_generation(&store, &task_id, 2).await;
    assert_eq!(
        runner.started(),
        vec!["first".to_string(), "second".to_string()],
        "the resumed generation really ran"
    );
    let result = tasks
        .read(&task_id)
        .expect("the resumed result is recorded");
    assert_eq!(result.summary, "second");
    assert_eq!(result.result_revision, 2);
    assert!(
        store
            .task_evaluator_bindings("turn:review")
            .expect("the bindings are readable")
            .is_empty(),
        "an ordinary child is not a review, so it has no evaluator binding"
    );
}
