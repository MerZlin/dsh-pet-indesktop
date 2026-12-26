//! Unified async wait + delivery: task results keep their existing receipts, and
//! `exec.start` terminal facts join the same projection and wait entry.
//!
//! No real model is used. The task cases run the real `TaskService` over a real store with a
//! controlled child runner; the exec cases start real OS processes through the real
//! `exec.start` / `exec.stop` tools; the harness cases use a scripted provider.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};

use pet_harness::async_inputs::{AsyncInputs, BranchLaneReader, BranchLanes};
use pet_harness::background_journal::{read_exec_branch, StoreBackgroundJournal};
use pet_harness::output_blob::StoreOutputBlob;
use pet_harness::task_messages::{read_task_branch, ResponseRecord, TaskMessages};
use pet_harness::tasks::{
    ChildRunContext, ChildRunOutcome, ChildRunner, ParentScope, ResultKind, SpawnRequest,
    TaskBudget, TaskConfig, TaskService, VerificationState, WorkspaceMode,
};
use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::{Category, ErrorClass, EventEnvelope, Outcome};
use pet_kernel::failpoint;
use pet_kernel::ports::{
    AsyncInputSource, BoxFut, ChildResultSource, ChildTurnScope, ModelCapabilities, ModelLimits,
    Provider, ProviderError, ProviderOutcome, ProviderRequest, ProviderSink, Role, Tool,
    ToolContext, ToolExecution,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::hooks::HookFuture;
use pet_loop::{
    ApprovalDecision, HookContext, HookDecision, HookPayload, HookPoint, LoopHook, ScriptedBroker,
    SharedSteering, SteeringInput, SteeringQueue, TurnControl,
};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_rpc::{ApprovalFanoutReply, ApprovalFanoutRequest, Backend, DisplayFanout, Fanout};
use pet_store::branch::BranchForkRequest;
use pet_store::{
    Activation, ConfigPatchRequest, NewEvent, Store, StoreOptions, TaskChildRow, TaskResultRow,
};
use pet_tools::background::{
    BackgroundJournal, BackgroundProcesses, ExecEndedRecord, ExecStart, ExecStartRecord, ExecStop,
};
use pet_tools::wait::WaitTool;

// ---------------------------------------------------------------------------
// task fixture: real service + store, controlled child runner
// ---------------------------------------------------------------------------

struct ChildControl {
    started: tokio::sync::Semaphore,
    release: tokio::sync::Semaphore,
    outcome: Mutex<Option<ChildRunOutcome>>,
}

impl Default for ChildControl {
    fn default() -> ChildControl {
        ChildControl {
            started: tokio::sync::Semaphore::new(0),
            release: tokio::sync::Semaphore::new(0),
            outcome: Mutex::new(None),
        }
    }
}

#[derive(Default)]
struct ControlledRunner {
    controls: Mutex<std::collections::HashMap<String, Arc<ChildControl>>>,
}

impl ControlledRunner {
    fn control(&self, task_id: &str) -> Arc<ChildControl> {
        self.controls
            .lock()
            .expect("controls")
            .entry(task_id.to_string())
            .or_insert_with(|| Arc::new(ChildControl::default()))
            .clone()
    }

    async fn wait_started(&self, task_id: &str) {
        let control = self.control(task_id);
        let _ = tokio::time::timeout(Duration::from_secs(5), control.started.acquire())
            .await
            .expect("the child starts in time")
            .expect("started permit");
    }

    fn finish(&self, task_id: &str, outcome: ChildRunOutcome) {
        let control = self.control(task_id);
        *control.outcome.lock().expect("outcome") = Some(outcome);
        control.release.add_permits(1);
    }
}

impl ChildRunner for ControlledRunner {
    fn run(&self, ctx: ChildRunContext, cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        let control = self.control(&ctx.task_id);
        Box::pin(async move {
            control.started.add_permits(1);
            let released = async {
                let _ = control.release.acquire().await;
            };
            tokio::select! {
                _ = released => control
                    .outcome
                    .lock()
                    .expect("outcome")
                    .take()
                    .unwrap_or_else(|| ChildRunOutcome::failed("no test outcome was set")),
                _ = cancel.cancelled() => {
                    ChildRunOutcome::cancelled("cancelled while running")
                }
            }
        })
    }
}

struct TaskFixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    tasks: Arc<TaskService>,
    background: Arc<BackgroundProcesses>,
    inputs: Arc<AsyncInputs>,
    runner: Arc<ControlledRunner>,
    identity: Identity,
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-async-wait-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn offer_steering(
    harness: &Harness,
    steering: &Arc<dyn SteeringQueue>,
    identity: &Identity,
    submission_id: &str,
    text: &str,
) {
    let payload = json!({"text": text});
    let dedup = DedupKey::from_identity(identity, submission_id);
    let receipt = match harness
        .store()
        .accept_submission(
            &dedup,
            &payload,
            &format!(
                "receipt:{}",
                submission_id
                    .strip_prefix("submission:")
                    .unwrap_or(submission_id)
            ),
            None,
        )
        .expect("steering accepted")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("steering conflict"),
    };
    steering.push(SteeringInput {
        submission_id: submission_id.to_string(),
        steering_receipt: pet_loop::SteeringReceipt {
            submission_id: submission_id.to_string(),
            accepted_at: receipt.accepted_at.clone(),
            target_turn_id: identity.turn_id.clone(),
            status: pet_loop::SteeringStatus::Accepted,
            reason: None,
        },
        receipt,
        text: text.to_string(),
    });
}

fn steering_input_for(
    store: &Store,
    identity: &Identity,
    submission_id: &str,
    text: &str,
) -> SteeringInput {
    let payload = json!({"text": text});
    let dedup = DedupKey::from_identity(identity, submission_id);
    let receipt = match store
        .accept_submission(
            &dedup,
            &payload,
            &format!(
                "receipt:{}",
                submission_id
                    .strip_prefix("submission:")
                    .unwrap_or(submission_id)
            ),
            None,
        )
        .expect("steering accepted")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("steering conflict"),
    };
    SteeringInput {
        submission_id: submission_id.to_string(),
        steering_receipt: pet_loop::SteeringReceipt {
            submission_id: submission_id.to_string(),
            accepted_at: receipt.accepted_at.clone(),
            target_turn_id: identity.turn_id.clone(),
            status: pet_loop::SteeringStatus::Accepted,
            reason: None,
        },
        receipt,
        text: text.to_string(),
    }
}

fn confirm_drained_into(queue: &SharedSteering, inputs: &AsyncInputs, identity: &Identity) -> bool {
    let mut confirm = |generation: Option<u64>| match generation {
        Some(generation) => inputs.steering_drained_at(identity, generation),
        None => inputs.steering_drained(identity),
    };
    queue.confirm_drained(&mut confirm)
}

async fn wait_reason_for(fixture: &TaskFixture, identity: &Identity, task_id: &str) -> Value {
    let execution = fixture
        .wait_as(
            identity,
            json!({"taskId": task_id, "timeoutMs": 40}),
            CancelToken::new(),
        )
        .await;
    execution.details.expect("details")["reason"].clone()
}

fn open_store(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root.join("store"),
        "profile:async-wait",
        "instance:async-wait",
        1,
    ))
    .expect("the store opens")
}

/// One real turn at a time in this binary.
///
/// `failpoint::arm` is process-global: while the drain-confirmation seam is armed (the steering
/// test below), a turn started by another test would satisfy `wait_hit`, and that test's
/// steering would then be drained before its own wait ran. Serializing the tests that start
/// turns keeps each seam test's choreography its own without changing what any of them assert.
static TURN_LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

async fn one_turn_at_a_time() -> tokio::sync::MutexGuard<'static, ()> {
    TURN_LOCK.lock().await
}

fn identity() -> Identity {
    Identity::new(
        "profile:async-wait",
        "instance:async-wait",
        1,
        "backend:local-harness",
        "session:wait",
        "branch:main",
    )
    .with_turn("turn:parent")
}

impl TaskFixture {
    fn new(label: &str) -> TaskFixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        let store = open_store(&root);
        let identity = identity();
        store
            .record_turn_start(&identity, "turn:parent", None)
            .expect("parent turn is recorded");
        let runner = Arc::new(ControlledRunner::default());
        let tasks = TaskService::new(
            TaskConfig::new(4),
            Arc::clone(&runner) as Arc<dyn ChildRunner>,
            root.join("tasks"),
        )
        .with_store(store.clone());
        let background = Arc::new(BackgroundProcesses::new());
        background.set_output_blob(Arc::new(StoreOutputBlob(store.clone())));
        background.set_retention_log(Arc::new(pet_harness::StoreRetentionLog::new(store.clone())));
        background.set_journal(Arc::new(
            pet_harness::background_journal::StoreBackgroundJournal::new(store.clone()),
        ));
        let inputs = Arc::new(AsyncInputs::new(
            store.clone(),
            Arc::clone(&tasks),
            Arc::clone(&background),
        ));
        TaskFixture {
            root,
            workspace,
            store,
            tasks,
            background,
            inputs,
            runner,
            identity,
        }
    }

    fn cleanup(self) {
        drop(self.inputs);
        drop(self.tasks);
        drop(self.store);
        let _ = std::fs::remove_dir_all(&self.root);
    }

    fn scope(&self, turn: &str) -> ChildTurnScope {
        ChildTurnScope {
            session_id: self.identity.session_id.clone(),
            branch_id: self.identity.branch_id.clone(),
            turn_id: turn.to_string(),
        }
    }

    fn tool_context(&self) -> ToolContext {
        ToolContext {
            identity: self.identity.clone().with_operation("operation:async-wait"),
            workspace_root: self.workspace.clone(),
            permission_revision: 1,
            non_interactive: true,
            outside_workspace: false,
        }
    }

    async fn spawn_child(&self, instruction: &str) -> String {
        self.spawn_child_with_detach(instruction, false).await
    }

    async fn spawn_child_with_detach(&self, instruction: &str, detach: bool) -> String {
        let parent = ParentScope::turn(
            "turn:parent",
            &self.identity.session_id,
            &self.workspace,
            16,
        );
        let receipt = self
            .tasks
            .spawn(
                &parent,
                SpawnRequest {
                    task: instruction.to_string(),
                    workspace_mode: WorkspaceMode::ReadOnly,
                    allowed_paths: Vec::new(),
                    budget: TaskBudget::requests(4),
                    deadline_ms: None,
                    role_id: None,
                    detach,
                    origin: Default::default(),
                },
            )
            .await
            .expect("the child spawns");
        receipt.task_id
    }

    async fn wait(&self, arguments: Value, cancel: CancelToken) -> ToolExecution {
        self.wait_as(&self.identity, arguments, cancel).await
    }

    async fn wait_as(
        &self,
        identity: &Identity,
        arguments: Value,
        cancel: CancelToken,
    ) -> ToolExecution {
        let tool = WaitTool::new(self.inputs.async_inputs());
        let mut ctx = self.tool_context();
        ctx.identity = identity.clone().with_operation("operation:async-wait");
        let prepared = tool.prepare(&arguments, &ctx).expect("wait prepares");
        tool.execute(&prepared, ctx, cancel).await
    }

    fn pending(&self, turn: &str) -> Option<(String, Vec<String>)> {
        ChildResultSource::adopted_for_turn(&*self.inputs, &self.scope(turn))
            .map(|adoption| (adoption.text, adoption.refs))
    }

    /// The next-request projection for an explicit identity: the same source, another
    /// session/branch. Nothing is cached per identity except by the source itself, which is
    /// exactly what a visibility test has to exercise.
    fn pending_on(&self, identity: &Identity, turn: &str) -> Option<(String, Vec<String>)> {
        let scope = ChildTurnScope {
            session_id: identity.session_id.clone(),
            branch_id: identity.branch_id.clone(),
            turn_id: turn.to_string(),
        };
        ChildResultSource::adopted_for_turn(&*self.inputs, &scope)
            .map(|adoption| (adoption.text, adoption.refs))
    }

    async fn spawn_child_for(&self, parent_turn: &str, session: &str, instruction: &str) -> String {
        let parent = ParentScope::turn(parent_turn, session, &self.workspace, 16);
        let receipt = self
            .tasks
            .spawn(
                &parent,
                SpawnRequest {
                    task: instruction.to_string(),
                    workspace_mode: WorkspaceMode::ReadOnly,
                    allowed_paths: Vec::new(),
                    budget: TaskBudget::requests(2),
                    deadline_ms: None,
                    role_id: None,
                    detach: false,
                    origin: Default::default(),
                },
            )
            .await
            .expect("the child spawns");
        receipt.task_id
    }

    fn accept(&self, turn: &str, refs: &[String]) {
        AsyncInputSource::accepted(&*self.inputs, &self.scope(turn), refs);
    }

    /// The same fixture with a test-owned lane reader, which is the only way to exercise a
    /// failed or slow projection read.
    fn with_lane_reader(self, reader: Arc<dyn BranchLaneReader>) -> TaskFixture {
        let inputs = Arc::new(
            AsyncInputs::new(
                self.store.clone(),
                Arc::clone(&self.tasks),
                Arc::clone(&self.background),
            )
            .with_lane_reader(reader),
        );
        TaskFixture { inputs, ..self }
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

async fn wait_until(mut done: impl FnMut() -> bool, label: &str) {
    let deadline = tokio::time::Instant::now() + Duration::from_secs(10);
    while tokio::time::Instant::now() < deadline {
        if done() {
            return;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    panic!("timed out waiting for {label}");
}

// ---------------------------------------------------------------------------
// tasks: wait, receipts, cancellation, late delivery
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn wait_returns_for_a_named_task_without_consuming_its_receipt() {
    let fixture = TaskFixture::new("task-named");
    let task_id = fixture.spawn_child("summarize the header").await;
    fixture.runner.wait_started(&task_id).await;

    let waiting = {
        let arguments = json!({"taskId": task_id, "timeoutMs": 10_000});
        // The wait runs in the test's own runtime; the child finishes below on another task.
        tokio::spawn({
            let inputs = Arc::clone(&fixture.inputs);
            let ctx = fixture.tool_context();
            let tool = WaitTool::new(inputs.async_inputs());
            async move {
                let prepared = tool.prepare(&arguments, &ctx).expect("prepare");
                tool.execute(&prepared, ctx, CancelToken::new()).await
            }
        })
    };
    tokio::time::sleep(Duration::from_millis(20)).await;
    assert!(
        !waiting.is_finished(),
        "wait must block until the child ends"
    );

    fixture
        .runner
        .finish(&task_id, committed("the header says nothing surprising"));
    let execution = waiting.await.expect("wait task finishes");
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let details = execution.details.expect("wait details");
    assert_eq!(details["reason"], json!("result"));
    assert_eq!(details["kind"], json!("task"));
    assert_eq!(details["taskId"], json!(task_id));
    assert_eq!(details["status"], json!("committed"));
    let receipt = format!("{task_id}@1");
    assert_eq!(details["receipt"], json!(receipt));

    // The wait did not mark the result read: the normal adoption path still carries it.
    let (text, refs) = fixture
        .pending("turn:parent")
        .expect("the result is still pending after wait");
    assert!(
        text.contains("the header says nothing surprising"),
        "{text}"
    );
    assert_eq!(refs, vec![receipt.clone()]);
    assert_eq!(
        fixture
            .store
            .task_results_unaccepted_in_scope(
                &fixture.identity.session_id,
                &fixture.identity.branch_id
            )
            .expect("unaccepted rows")
            .len(),
        1,
        "wait must not consume the durable receipt"
    );

    fixture.accept("turn:parent", &refs);
    assert!(
        fixture.pending("turn:parent").is_none(),
        "acceptance is still the normal request's job"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn wait_any_returns_the_first_completion_across_two_children() {
    let fixture = TaskFixture::new("task-any");
    let first = fixture.spawn_child("first job").await;
    let second = fixture.spawn_child("second job").await;
    fixture.runner.wait_started(&first).await;
    fixture.runner.wait_started(&second).await;

    let waiting = {
        let inputs = Arc::clone(&fixture.inputs);
        let ctx = fixture.tool_context();
        tokio::spawn(async move {
            let tool = WaitTool::new(inputs.async_inputs());
            let arguments = json!({"timeoutMs": 10_000});
            let prepared = tool.prepare(&arguments, &ctx).expect("prepare");
            tool.execute(&prepared, ctx, CancelToken::new()).await
        })
    };
    tokio::time::sleep(Duration::from_millis(20)).await;
    fixture.runner.finish(&second, committed("second result"));
    let execution = waiting.await.expect("wait finishes");
    let details = execution.details.expect("details");
    assert_eq!(details["taskId"], json!(second), "{details}");
    assert_eq!(details["status"], json!("committed"));

    fixture.runner.finish(&first, committed("first result"));
    wait_until(
        || {
            fixture
                .store
                .task_results_unaccepted_in_scope(
                    &fixture.identity.session_id,
                    &fixture.identity.branch_id,
                )
                .map(|rows| rows.len() == 2)
                .unwrap_or(false)
        },
        "both child results",
    )
    .await;
    let (text, refs) = fixture
        .pending("turn:parent")
        .expect("both results pending");
    assert!(text.contains("first result"), "{text}");
    assert!(text.contains("second result"), "{text}");
    assert_eq!(refs.len(), 2);
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cancelled_task_does_not_wake_wait() {
    let fixture = TaskFixture::new("task-cancel");
    let task_id = fixture.spawn_child("work that gets stopped").await;
    fixture.runner.wait_started(&task_id).await;

    let waiting = {
        let inputs = Arc::clone(&fixture.inputs);
        let ctx = fixture.tool_context();
        let task_id = task_id.clone();
        tokio::spawn(async move {
            let tool = WaitTool::new(inputs.async_inputs());
            let arguments = json!({"taskId": task_id, "timeoutMs": 300});
            let prepared = tool.prepare(&arguments, &ctx).expect("prepare");
            tool.execute(&prepared, ctx, CancelToken::new()).await
        })
    };
    tokio::time::sleep(Duration::from_millis(20)).await;
    assert!(fixture.tasks.cancel(&task_id), "cancel is accepted");
    let execution = waiting.await.expect("wait finishes");
    let details = execution.details.expect("details");
    assert_eq!(
        details["reason"],
        json!("timeout"),
        "a cancelled task must not manufacture a completion wake: {details}"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn wait_wakes_on_steering_and_on_turn_cancel() {
    let fixture = TaskFixture::new("task-steer-cancel");
    let task_id = fixture.spawn_child("still running").await;
    fixture.runner.wait_started(&task_id).await;

    let steering = {
        let inputs = Arc::clone(&fixture.inputs);
        let ctx = fixture.tool_context();
        let identity = fixture.identity.clone();
        let task_id = task_id.clone();
        tokio::spawn(async move {
            let tool = WaitTool::new(inputs.async_inputs());
            let arguments = json!({"taskId": task_id, "timeoutMs": 10_000});
            let prepared = tool.prepare(&arguments, &ctx).expect("prepare");
            let executor =
                tokio::spawn(async move { tool.execute(&prepared, ctx, CancelToken::new()).await });
            tokio::time::sleep(Duration::from_millis(20)).await;
            inputs.steering_arrived(&identity);
            executor.await.expect("executor")
        })
    };
    let execution = steering.await.expect("steering wait");
    assert_eq!(
        execution.details.expect("details")["reason"],
        json!("user_steer"),
        "{}",
        execution.summary
    );

    fixture.inputs.steering_drained(&fixture.identity);
    let waiting = {
        let inputs = Arc::clone(&fixture.inputs);
        let ctx = fixture.tool_context();
        let cancel = CancelToken::new();
        let cancel_for_task = cancel.clone();
        let task_id = task_id.clone();
        let executor = tokio::spawn(async move {
            let tool = WaitTool::new(inputs.async_inputs());
            let arguments = json!({"taskId": task_id, "timeoutMs": 10_000});
            let prepared = tool.prepare(&arguments, &ctx).expect("prepare");
            tool.execute(&prepared, ctx, cancel).await
        });
        tokio::time::sleep(Duration::from_millis(20)).await;
        cancel_for_task.cancel("user_stop", "2026-12-20T00:00:00.000Z");
        executor.await.expect("executor")
    };
    let details = waiting.details.expect("details");
    assert_eq!(details["reason"], json!("interrupted"), "{details}");
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn steering_epochs_keep_pending_input_visible_to_consecutive_waits() {
    let fixture = TaskFixture::new("steering-epochs");
    let task_id = fixture.spawn_child("hold while steering arrives").await;
    fixture.runner.wait_started(&task_id).await;
    fixture.inputs.steering_arrived(&fixture.identity);

    for label in ["first wait", "second wait"] {
        let execution = fixture
            .wait(
                json!({"taskId": task_id, "timeoutMs": 50}),
                CancelToken::new(),
            )
            .await;
        assert_eq!(
            execution.details.expect("details")["reason"],
            json!("user_steer"),
            "{label}"
        );
    }

    fixture.inputs.steering_drained(&fixture.identity);
    let drained = fixture
        .wait(
            json!({"taskId": task_id, "timeoutMs": 20}),
            CancelToken::new(),
        )
        .await;
    assert_eq!(
        drained.details.expect("details")["reason"],
        json!("timeout")
    );

    fixture.inputs.steering_arrived(&fixture.identity);
    let new_arrival = fixture
        .wait(
            json!({"taskId": task_id, "timeoutMs": 50}),
            CancelToken::new(),
        )
        .await;
    assert_eq!(
        new_arrival.details.expect("details")["reason"],
        json!("user_steer")
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_late_observer_after_adoption_does_not_resurrect_pending_steering() {
    let fixture = TaskFixture::new("steering-late-observer");
    let task_id = fixture.spawn_child("hold while steering is adopted").await;
    fixture.runner.wait_started(&task_id).await;
    let identity = fixture.identity.clone();
    let queue = Arc::new(SharedSteering::new());
    let first_offer = Arc::new(AtomicBool::new(true));
    let (entered_tx, entered_rx) = std::sync::mpsc::channel::<()>();
    let (release_tx, release_rx) = std::sync::mpsc::channel::<()>();
    let release_rx = Mutex::new(release_rx);
    let entered_tx = Mutex::new(entered_tx);
    // Reverse barrier: after the enqueue critical section, before the arrival observer.
    let barrier = Arc::clone(&first_offer);
    queue.observe_offers_with_generation(Arc::new(move |_generation| {
        if barrier.swap(false, Ordering::SeqCst) {
            let _ = entered_tx.lock().expect("entered sender").send(());
            let gate = release_rx.lock().expect("release gate");
            let _ = gate.recv();
        }
    }));
    let inputs_observer = Arc::clone(&fixture.inputs);
    let identity_observer = identity.clone();
    queue.observe_offers_with_generation(Arc::new(move |generation| {
        inputs_observer.steering_arrived_at(&identity_observer, generation);
    }));

    let submission = "submission:late-observer";
    let offer = {
        let store = fixture.store.clone();
        let identity = identity.clone();
        let queue = Arc::clone(&queue);
        std::thread::spawn(move || {
            let input = steering_input_for(&store, &identity, submission, "already adopted");
            queue.push(input);
        })
    };
    entered_rx
        .recv_timeout(Duration::from_secs(10))
        .expect("the offer reaches the barrier after enqueue and before its observer");
    // The item is enqueued; the loop adopts it and confirms the empty queue before the
    // arrival observer has delivered its notification.
    let queued = queue.queued(false);
    assert_eq!(
        queued.len(),
        1,
        "the offered input is pending before adoption"
    );
    queue.admitted(submission);
    assert!(
        confirm_drained_into(&queue, &fixture.inputs, &identity),
        "the queue is empty once the input is adopted"
    );
    release_tx.send(()).expect("release the observer barrier");
    offer.join().expect("offer thread joins");

    let stale = fixture
        .wait(
            json!({"taskId": task_id, "timeoutMs": 60}),
            CancelToken::new(),
        )
        .await;
    let stale_reason = stale.details.expect("details")["reason"].clone();
    if stale_reason != json!("timeout") {
        drop(queue);
        fixture.cleanup();
        panic!(
            "the late observer resurrected an adopted input: {stale_reason} ({})",
            stale.summary
        );
    }

    // A genuinely new steering input is still pending and wakes consecutive waits until
    // the loop adopts and confirms it.
    let second = "submission:after-late-observer";
    queue.push(steering_input_for(
        &fixture.store,
        &identity,
        second,
        "new correction",
    ));
    for label in ["first wait", "second wait"] {
        let execution = fixture
            .wait(
                json!({"taskId": task_id, "timeoutMs": 60}),
                CancelToken::new(),
            )
            .await;
        assert_eq!(
            execution.details.expect("details")["reason"],
            json!("user_steer"),
            "{label} must see the new real input"
        );
    }
    let _ = queue.queued(false);
    queue.admitted(second);
    assert!(confirm_drained_into(&queue, &fixture.inputs, &identity));
    let drained = fixture
        .wait(
            json!({"taskId": task_id, "timeoutMs": 30}),
            CancelToken::new(),
        )
        .await;
    let drained_reason = drained.details.expect("details")["reason"].clone();

    drop(queue);
    fixture.cleanup();
    assert_eq!(
        drained_reason,
        json!("timeout"),
        "a drained input must not repeat on later waits"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn confirmation_advances_only_the_adopted_generation() {
    let fixture = TaskFixture::new("steering-partial-confirm");
    let task_id = fixture.spawn_child("hold while steering is adopted").await;
    fixture.runner.wait_started(&task_id).await;
    let identity = fixture.identity.clone();
    let queue = Arc::new(SharedSteering::new());
    let offers = Arc::new(AtomicUsize::new(0));
    let (entered_tx, entered_rx) = std::sync::mpsc::channel::<()>();
    let (release_tx, release_rx) = std::sync::mpsc::channel::<()>();
    let release_rx = Mutex::new(release_rx);
    let entered_tx = Mutex::new(entered_tx);
    // The second offer stops after enqueue and before its arrival observer.
    let counter = Arc::clone(&offers);
    queue.observe_offers_with_generation(Arc::new(move |_generation| {
        if counter.fetch_add(1, Ordering::SeqCst) == 1 {
            let _ = entered_tx.lock().expect("entered sender").send(());
            let gate = release_rx.lock().expect("release gate");
            let _ = gate.recv();
        }
    }));
    let inputs_observer = Arc::clone(&fixture.inputs);
    let identity_observer = identity.clone();
    queue.observe_offers_with_generation(Arc::new(move |generation| {
        inputs_observer.steering_arrived_at(&identity_observer, generation);
    }));

    let first = "submission:partial-first";
    let second = "submission:partial-second";
    queue.push(steering_input_for(
        &fixture.store,
        &identity,
        first,
        "first correction",
    ));
    let offer = {
        let store = fixture.store.clone();
        let identity = identity.clone();
        let queue = Arc::clone(&queue);
        std::thread::spawn(move || {
            queue.push(steering_input_for(
                &store,
                &identity,
                second,
                "second correction",
            ));
        })
    };
    entered_rx
        .recv_timeout(Duration::from_secs(10))
        .expect("the second offer reaches the barrier before its observer");
    let _ = queue.queued(false);
    queue.admitted(first);
    assert!(
        !confirm_drained_into(&queue, &fixture.inputs, &identity),
        "the second input is still pending after only the first was adopted"
    );
    let before_release = fixture
        .wait(
            json!({"taskId": task_id, "timeoutMs": 40}),
            CancelToken::new(),
        )
        .await;
    let before_reason = before_release.details.expect("details")["reason"].clone();
    if before_reason != json!("timeout") {
        release_tx.send(()).ok();
        offer.join().ok();
        drop(queue);
        fixture.cleanup();
        panic!(
            "confirming the first generation must clear its arrival without confirming the \
             pending second generation: {before_reason} ({})",
            before_release.summary
        );
    }
    release_tx.send(()).expect("release the second observer");
    offer.join().expect("offer thread joins");

    let second_pending = fixture
        .wait(
            json!({"taskId": task_id, "timeoutMs": 60}),
            CancelToken::new(),
        )
        .await;
    assert_eq!(
        second_pending.details.expect("details")["reason"],
        json!("user_steer"),
        "the second offer's own observer must still make it pending"
    );
    let _ = queue.queued(false);
    queue.admitted(second);
    assert!(confirm_drained_into(&queue, &fixture.inputs, &identity));
    let drained = fixture
        .wait(
            json!({"taskId": task_id, "timeoutMs": 30}),
            CancelToken::new(),
        )
        .await;
    let drained_reason = drained.details.expect("details")["reason"].clone();

    drop(queue);
    fixture.cleanup();
    assert_eq!(drained_reason, json!("timeout"));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn interleaved_turns_on_one_thread_keep_their_steering_generations_separate() {
    let fixture = TaskFixture::new("steering-interleaved-turns");
    let task_id = fixture.spawn_child("hold while two turns steer").await;
    fixture.runner.wait_started(&task_id).await;
    let identity_a = fixture.identity.clone().with_turn("turn:interleave-a");
    let identity_b = fixture.identity.clone().with_turn("turn:interleave-b");
    let queue_a = Arc::new(SharedSteering::new());
    let queue_b = Arc::new(SharedSteering::new());
    for (queue, identity) in [(&queue_a, &identity_a), (&queue_b, &identity_b)] {
        let inputs = Arc::clone(&fixture.inputs);
        let identity = identity.clone();
        queue.observe_offers_with_generation(Arc::new(move |generation| {
            inputs.steering_arrived_at(&identity, generation);
        }));
    }

    let first_a = "submission:interleave-a1";
    let first_b = "submission:interleave-b1";
    queue_a.push(steering_input_for(
        &fixture.store,
        &identity_a,
        first_a,
        "a one",
    ));
    queue_b.push(steering_input_for(
        &fixture.store,
        &identity_b,
        first_b,
        "b one",
    ));
    assert_eq!(
        wait_reason_for(&fixture, &identity_a, &task_id).await,
        json!("user_steer"),
        "turn A sees its own offer"
    );
    assert_eq!(
        wait_reason_for(&fixture, &identity_b, &task_id).await,
        json!("user_steer"),
        "turn B sees its own offer at the same generation number"
    );

    let _ = queue_a.queued(false);
    queue_a.admitted(first_a);
    assert!(confirm_drained_into(&queue_a, &fixture.inputs, &identity_a));
    assert_eq!(
        wait_reason_for(&fixture, &identity_a, &task_id).await,
        json!("timeout"),
        "confirming turn A drains only turn A"
    );
    assert_eq!(
        wait_reason_for(&fixture, &identity_b, &task_id).await,
        json!("user_steer"),
        "turn B stays pending when turn A confirms the same generation number"
    );

    let second_a = "submission:interleave-a2";
    queue_a.push(steering_input_for(
        &fixture.store,
        &identity_a,
        second_a,
        "a two",
    ));
    assert_eq!(
        wait_reason_for(&fixture, &identity_a, &task_id).await,
        json!("user_steer")
    );
    let _ = queue_b.queued(false);
    queue_b.admitted(first_b);
    assert!(confirm_drained_into(&queue_b, &fixture.inputs, &identity_b));
    assert_eq!(
        wait_reason_for(&fixture, &identity_b, &task_id).await,
        json!("timeout")
    );
    assert_eq!(
        wait_reason_for(&fixture, &identity_a, &task_id).await,
        json!("user_steer"),
        "confirming turn B's first generation does not clear turn A's second generation"
    );

    let _ = queue_a.queued(false);
    queue_a.admitted(second_a);
    assert!(confirm_drained_into(&queue_a, &fixture.inputs, &identity_a));
    let a_drained = wait_reason_for(&fixture, &identity_a, &task_id).await;
    drop(queue_a);
    drop(queue_b);
    fixture.cleanup();
    assert_eq!(a_drained, json!("timeout"));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn late_result_after_parent_end_waits_for_the_next_request() {
    let fixture = TaskFixture::new("task-late");
    let task_id = fixture.spawn_child("runs past the parent turn").await;
    fixture.runner.wait_started(&task_id).await;

    // The parent turn reaches its terminal while the child is still running.
    let ended = fixture.tasks.end_turn("turn:parent");
    assert!(
        ended.kept,
        "the running child keeps the parent's ledger: {ended:?}"
    );
    fixture
        .runner
        .finish(&task_id, committed("late child result"));
    wait_until(
        || {
            fixture
                .store
                .task_results_unaccepted_in_scope(
                    &fixture.identity.session_id,
                    &fixture.identity.branch_id,
                )
                .map(|rows| rows.len() == 1)
                .unwrap_or(false)
        },
        "the late result to land",
    )
    .await;

    // The next turn's request still sees the unaccepted receipt in the same session/branch scope.
    let (text, refs) = fixture.pending("turn:next").expect("late result pending");
    assert!(text.contains("late child result"), "{text}");
    assert_eq!(refs, vec![format!("{task_id}@1")]);
    fixture.accept("turn:next", &refs);
    assert!(fixture.pending("turn:next").is_none());
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn fish_on_plain_and_detached_spawns_share_the_same_wait_path() {
    let fixture = TaskFixture::new("fish-on");
    fixture
        .store
        .config_patch(ConfigPatchRequest {
            namespace: pet_harness::config_service::CONNECTIONS_NAMESPACE.to_string(),
            expected_revision: None,
            document: json!({"fishSchool": {"enabled": true}}),
            fingerprint: json!({"fishSchool": {"enabled": true}}),
            mutation_id: "mutation:async-wait-fish-on".to_string(),
            activation: Activation::Applied,
        })
        .expect("fish school switch is written");
    assert!(fixture.tasks.fish_school_enabled());

    let plain = fixture.spawn_child("plain job with the school on").await;
    fixture.runner.wait_started(&plain).await;
    fixture.runner.finish(&plain, committed("plain result"));
    let execution = fixture
        .wait(
            json!({"taskId": plain, "timeoutMs": 10_000}),
            CancelToken::new(),
        )
        .await;
    assert_eq!(
        execution.details.expect("details")["status"],
        json!("committed"),
        "{}",
        execution.summary
    );
    let (_, refs) = fixture
        .pending("turn:parent")
        .expect("plain result pending");
    fixture.accept("turn:parent", &refs);

    let detached = fixture
        .spawn_child_with_detach("detached job with the school on", true)
        .await;
    fixture.runner.wait_started(&detached).await;
    let ended = fixture.tasks.end_turn("turn:parent");
    assert!(
        ended.kept,
        "detached work keeps the parent's ledger: {ended:?}"
    );
    fixture
        .runner
        .finish(&detached, committed("detached late result"));
    wait_until(
        || {
            fixture
                .store
                .task_results_unaccepted_in_scope(
                    &fixture.identity.session_id,
                    &fixture.identity.branch_id,
                )
                .map(|rows| rows.len() == 1)
                .unwrap_or(false)
        },
        "the detached late result",
    )
    .await;
    let (text, refs) = fixture
        .pending("turn:next")
        .expect("late detached result pending");
    assert!(text.contains("detached late result"), "{text}");
    assert_eq!(refs, vec![format!("{detached}@1")]);
    fixture.accept("turn:next", &refs);
    assert!(fixture.pending("turn:next").is_none());
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// exec.start: terminal fact, receipt projection, cancellation
// ---------------------------------------------------------------------------

fn quick_program() -> (String, Vec<String>) {
    if cfg!(windows) {
        (
            "ping".to_string(),
            vec!["-n".into(), "1".into(), "127.0.0.1".into()],
        )
    } else {
        ("sh".to_string(), vec!["-c".into(), "echo hello".into()])
    }
}

fn slow_program() -> (String, Vec<String>) {
    if cfg!(windows) {
        (
            "ping".to_string(),
            vec!["-n".into(), "30".into(), "127.0.0.1".into()],
        )
    } else {
        ("sleep".to_string(), vec!["30".into()])
    }
}

async fn start_exec(fixture: &TaskFixture, (program, args): (String, Vec<String>)) -> String {
    let tool = ExecStart::new(Arc::clone(&fixture.background));
    let ctx = fixture.tool_context();
    let arguments = json!({"program": program, "args": args});
    let prepared = tool.prepare(&arguments, &ctx).expect("exec.start prepares");
    let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        execution.summary
    );
    execution.details.expect("exec.start details")["taskId"]
        .as_str()
        .expect("taskId")
        .to_string()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn exec_terminal_fact_joins_the_same_wait_and_receipt_projection() {
    let fixture = TaskFixture::new("exec-terminal");
    let exec_id = start_exec(&fixture, quick_program()).await;
    assert!(
        exec_id.starts_with("bg-"),
        "exec ids stay in the existing namespace: {exec_id}"
    );

    let execution = fixture
        .wait(
            json!({"taskId": exec_id, "timeoutMs": 10_000}),
            CancelToken::new(),
        )
        .await;
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let details = execution.details.expect("wait details");
    assert_eq!(details["reason"], json!("result"), "{details}");
    assert_eq!(details["kind"], json!("exec"), "{details}");
    assert_eq!(details["taskId"], json!(exec_id), "{details}");
    assert_eq!(details["status"], json!("completed"), "{details}");
    let receipt = format!("exec:{exec_id}@1");
    assert_eq!(details["receipt"], json!(receipt), "{details}");

    let (text, refs) = fixture
        .pending("turn:parent")
        .expect("the exec terminal fact is projected as a receipt");
    assert!(text.contains(&exec_id), "{text}");
    assert!(text.contains("completed"), "{text}");
    assert!(text.contains("stdout"), "{text}");
    assert_eq!(refs, vec![receipt.clone()]);
    assert!(
        !text.contains("ask the user"),
        "the projection is information, not a fabricated user request: {text}"
    );

    fixture.accept("turn:parent", &refs);
    assert!(
        fixture.pending("turn:parent").is_none(),
        "the same receipt mechanism records exec acceptance once"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn stopped_exec_does_not_wake_wait_or_project_as_completion() {
    let fixture = TaskFixture::new("exec-cancel");
    let exec_id = start_exec(&fixture, slow_program()).await;

    let waiting = {
        let inputs = Arc::clone(&fixture.inputs);
        let ctx = fixture.tool_context();
        let exec_id = exec_id.clone();
        tokio::spawn(async move {
            let tool = WaitTool::new(inputs.async_inputs());
            let arguments = json!({"taskId": exec_id, "timeoutMs": 400});
            let prepared = tool.prepare(&arguments, &ctx).expect("prepare");
            tool.execute(&prepared, ctx, CancelToken::new()).await
        })
    };
    tokio::time::sleep(Duration::from_millis(30)).await;
    let stop = ExecStop::new(Arc::clone(&fixture.background));
    let ctx = fixture.tool_context();
    let prepared = stop
        .prepare(&json!({"taskId": exec_id}), &ctx)
        .expect("exec.stop prepares");
    let stopped = stop.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(
        stopped.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{}",
        stopped.summary
    );

    let execution = waiting.await.expect("wait ends");
    let details = execution.details.expect("details");
    assert_eq!(
        details["reason"],
        json!("timeout"),
        "a stopped process must not manufacture a completion wake: {details}"
    );
    assert!(
        fixture.pending("turn:parent").is_none(),
        "a stopped exec is not a completion projection"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// harness wiring: wait is offered, exec terminal reaches the next request once,
// and real steering reaches a waiting tool
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn harness_wait_delivers_exec_terminal_to_the_next_request_only_once() {
    let _turn = one_turn_at_a_time().await;
    if !cfg!(windows) {
        return;
    }
    let root = temp_root("harness-exec");
    let workspace = root.join("workspace");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "exec.start".to_string(),
            arguments: json!({"program": "ping", "args": ["-n", "2", "127.0.0.1"]}),
            delay_ms: None,
        }]),
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "wait".to_string(),
            arguments: json!({"taskId": "bg-1", "timeoutMs": 10_000}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("exec result acknowledged"),
        ScriptedTurn::text("next turn answered"),
    ])));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.profile_id = "profile:async-harness".to_string();
    let harness = Harness::open(config)
        .expect("harness opens")
        .with_workflow(ApprovalPolicy::Allow)
        .with_provider(provider.clone());
    let identity = harness.instance_identity().with_turn("turn:async-exec-1");
    harness
        .run_once(
            identity,
            "submission:async-exec-1",
            &json!({"text": "start and wait"}),
            TurnControl::headless(CancelToken::new()),
        )
        .await
        .expect("the first turn runs");
    assert_eq!(provider.call_count(), 3);
    let requests = provider.requests();
    let third = &requests[2];
    let tool_results: Vec<&str> = third
        .messages
        .iter()
        .filter(|message| message.role == Role::Tool)
        .map(|message| message.text.as_str())
        .collect();
    assert!(
        tool_results
            .iter()
            .any(|text| text.contains("wait ended: exec bg-1 completed")),
        "the model-facing wait result reports the exec terminal: {tool_results:?}"
    );
    assert!(
        third.messages.iter().any(|message| {
            message.text.contains("Background processes that finished")
                && message.text.contains("bg-1")
        }),
        "the next request gets the exec terminal projection: {:#?}",
        third
            .messages
            .iter()
            .map(|message| message.text.as_str())
            .collect::<Vec<_>>()
    );

    let second = harness.instance_identity().with_turn("turn:async-exec-2");
    harness
        .run_once(
            second,
            "submission:async-exec-2",
            &json!({"text": "next turn"}),
            TurnControl::headless(CancelToken::new()),
        )
        .await
        .expect("the second turn runs");
    let requests = provider.requests();
    let fourth = requests.last().expect("fourth request");
    assert!(
        fourth
            .messages
            .iter()
            .all(|message| !message.text.contains("Background processes that finished")),
        "an accepted exec receipt is not delivered twice"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn harness_real_steering_wakes_the_wait_tool() {
    let _turn = one_turn_at_a_time().await;
    let root = temp_root("harness-steer");
    let workspace = root.join("workspace");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "exec.start".to_string(),
            arguments: json!({"program": "ping", "args": ["-n", "30", "127.0.0.1"]}),
            delay_ms: None,
        }]),
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "wait".to_string(),
            arguments: json!({"timeoutMs": 30_000}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("steering acknowledged"),
    ])));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.profile_id = "profile:async-steer".to_string();
    let harness = Harness::open(config)
        .expect("harness opens")
        .with_workflow(ApprovalPolicy::Allow)
        .with_provider(provider.clone());
    let identity = harness.instance_identity().with_turn("turn:async-steer");
    let steering: Arc<dyn SteeringQueue> = Arc::new(SharedSteering::new());
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::clone(&steering),
    };
    let harness_for_task = harness.clone();
    let identity_for_task = identity.clone();
    let running = tokio::spawn(async move {
        harness_for_task
            .run_once(
                identity_for_task,
                "submission:async-steer",
                &json!({"text": "wait, then I will steer"}),
                control,
            )
            .await
    });

    provider.wait_for_call().await;
    let started = std::time::Instant::now();
    while provider.call_count() < 2 && started.elapsed() < Duration::from_secs(5) {
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
    assert!(
        provider.call_count() >= 2,
        "the model must reach the wait tool call before steering is offered"
    );
    offer_steering(
        &harness,
        &steering,
        &identity,
        "submission:async-steer-note",
        "please steer now",
    );

    let report = tokio::time::timeout(Duration::from_secs(15), running)
        .await
        .expect("the turn finishes promptly")
        .expect("task joins")
        .expect("the turn succeeds");
    assert!(
        matches!(
            report.terminal_state,
            pet_kernel::event::TerminalState::Completed
                | pet_kernel::event::TerminalState::DeliveredUnverified
        ),
        "the turn delivered: {:?}",
        report.terminal_state
    );
    assert_eq!(provider.call_count(), 3);
    let requests = provider.requests();
    let third = requests.last().expect("third request");
    assert!(
        third.messages.iter().any(|message| {
            message.role == Role::Tool && message.text.contains("wait ended: steer")
        }),
        "real steering must end wait with user_steer: {:#?}",
        third
            .messages
            .iter()
            .map(|message| (message.role, message.text.as_str()))
            .collect::<Vec<_>>()
    );
    assert!(
        third
            .messages
            .iter()
            .any(|message| message.text.contains("please steer now")),
        "the steering input reaches the next request"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn steering_arriving_beside_empty_confirmation_still_wakes_wait() {
    let _turn = one_turn_at_a_time().await;
    let root = temp_root("harness-steer-confirmation");
    let workspace = root.join("workspace");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "wait".to_string(),
            arguments: json!({"timeoutMs": 20}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("steering acknowledged"),
    ])));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.profile_id = "profile:async-steer-confirm".to_string();
    let harness = Harness::open(config)
        .expect("harness opens")
        .with_workflow(ApprovalPolicy::Allow)
        .with_provider(provider.clone());
    let identity = harness
        .instance_identity()
        .with_turn("turn:async-steer-confirm");
    let steering: Arc<dyn SteeringQueue> = Arc::new(SharedSteering::new());
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::clone(&steering),
    };
    let seam = failpoint::arm(failpoint::STEERING_BEFORE_DRAIN_CONFIRMATION);
    let running = tokio::spawn({
        let harness = harness.clone();
        let identity = identity.clone();
        async move {
            harness
                .run_once(
                    identity,
                    "submission:async-steer-confirm",
                    &json!({"text": "read, then handle my steering"}),
                    control,
                )
                .await
        }
    });
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "the turn reaches its first empty-queue confirmation"
    );
    offer_steering(
        &harness,
        &steering,
        &identity,
        "submission:async-steer-confirm-note",
        "steer beside confirmation",
    );
    seam.release();
    tokio::time::timeout(Duration::from_secs(20), running)
        .await
        .expect("the turn finishes")
        .expect("task joins")
        .expect("turn succeeds");
    assert_eq!(provider.call_count(), 2);
    let requests = provider.requests();
    let second = requests.last().expect("second request");
    assert!(
        second.messages.iter().any(|message| {
            message.role == Role::Tool && message.text.contains("wait ended: steer")
        }),
        "an offer beside the empty check must remain a pending user_steer: {:#?}",
        second
            .messages
            .iter()
            .map(|message| (message.role, message.text.as_str()))
            .collect::<Vec<_>>()
    );
    let _ = std::fs::remove_dir_all(&root);
}

struct StepContinuingGate {
    first: AtomicBool,
    entered: tokio::sync::mpsc::UnboundedSender<()>,
    release: tokio::sync::watch::Receiver<bool>,
}

impl LoopHook for StepContinuingGate {
    fn id(&self) -> &str {
        "async-wait.test.step-continuing-gate"
    }

    fn points(&self) -> &'static [HookPoint] {
        &[HookPoint::StepContinuing]
    }

    fn handle<'a>(
        &'a self,
        _context: &'a HookContext,
        _payload: &'a HookPayload,
    ) -> HookFuture<'a> {
        Box::pin(async move {
            if self.first.swap(false, Ordering::SeqCst) {
                let _ = self.entered.send(());
                let mut release = self.release.clone();
                let _ = release.wait_for(|released| *released).await;
            }
            Ok(HookDecision::Allow)
        })
    }
}

struct ObservingProvider {
    inner: ScriptedProvider,
    requests: Mutex<Vec<ProviderRequest>>,
    reached: tokio::sync::Notify,
}

impl ObservingProvider {
    fn new(script: Script) -> ObservingProvider {
        ObservingProvider {
            inner: ScriptedProvider::new(script),
            requests: Mutex::new(Vec::new()),
            reached: tokio::sync::Notify::new(),
        }
    }

    fn requests(&self) -> Vec<ProviderRequest> {
        self.requests.lock().expect("requests lock").clone()
    }

    async fn wait_for_calls(&self, count: usize) {
        tokio::time::timeout(Duration::from_secs(10), async {
            loop {
                let notified = self.reached.notified();
                if self.requests().len() >= count {
                    return;
                }
                notified.await;
            }
        })
        .await
        .unwrap_or_else(|_| panic!("the provider did not reach call {count}"));
    }
}

impl Provider for ObservingProvider {
    fn provider_id(&self) -> &str {
        self.inner.provider_id()
    }

    fn default_model_id(&self) -> &str {
        self.inner.default_model_id()
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        self.inner.model_limits()
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        self.inner.model_capabilities()
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.requests
            .lock()
            .expect("requests lock")
            .push(request.clone());
        self.reached.notify_waiters();
        self.inner.stream(request, sink, cancel)
    }
}

struct EventProbe {
    events: tokio::sync::mpsc::UnboundedSender<EventEnvelope>,
}

impl Fanout for EventProbe {
    fn durable(&self, event: &EventEnvelope) {
        let _ = self.events.send(event.clone());
    }

    fn display(&self, _update: DisplayFanout) {}

    fn diagnostic(&self, _identity: &Identity, _kind: &str, _note: &str) {}

    fn request_approval<'a>(
        &'a self,
        _request: ApprovalFanoutRequest,
    ) -> BoxFut<'a, ApprovalFanoutReply> {
        Box::pin(async { panic!("the approval fixture does not ask for approval") })
    }
}

fn wait_tool_results(request: &ProviderRequest) -> Vec<&str> {
    request
        .messages
        .iter()
        .filter(|message| message.role == Role::Tool && message.text.contains("wait ended"))
        .map(|message| message.text.as_str())
        .collect()
}

fn steering_request() -> Script {
    Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "exec.start".to_string(),
            arguments: json!({"program": "ping", "args": ["-n", "30", "127.0.0.1"]}),
            delay_ms: None,
        }]),
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "wait".to_string(),
            arguments: json!({"timeoutMs": 250}),
            delay_ms: None,
        }]),
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "wait".to_string(),
            arguments: json!({"timeoutMs": 30_000}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("steering acknowledged"),
    ])
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn pending_steering_adopted_before_offer_does_not_wake_the_next_wait() {
    let _turn = one_turn_at_a_time().await;
    let root = temp_root("harness-steer-pending-offer");
    let workspace = root.join("workspace");
    let provider = Arc::new(ObservingProvider::new(steering_request()));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.profile_id = "profile:async-steer-pending-offer".to_string();
    let harness = Arc::new(
        Harness::open(config)
            .expect("harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(provider.clone()),
    );
    let identity = harness.instance_identity();
    let (events_tx, mut events_rx) = tokio::sync::mpsc::unbounded_channel();
    harness.attach_fanout(Arc::new(EventProbe { events: events_tx }));
    let (entered_tx, mut entered_rx) = tokio::sync::mpsc::unbounded_channel();
    let (release_tx, release_rx) = tokio::sync::watch::channel(false);
    harness
        .hooks()
        .register(
            &identity.session_id,
            Arc::new(StepContinuingGate {
                first: AtomicBool::new(true),
                entered: entered_tx,
                release: release_rx,
            }),
        )
        .expect("hook registers");
    let seam = failpoint::arm(pet_loop::recovery::STEERING_AFTER_PENDING_SAVE);

    let payload = json!({"text": "start the background process, then wait"});
    let submission = "submission:steer-pending-primary";
    let accepted = Backend::accept(harness.as_ref(), &identity, submission, &payload, None)
        .expect("primary accepted");
    let turn_id = Backend::start_turn(
        harness.as_ref(),
        &identity,
        accepted.receipt(),
        submission,
        &payload,
    )
    .expect("primary starts")
    .expect("the harness names its turn");
    tokio::time::timeout(Duration::from_secs(10), entered_rx.recv())
        .await
        .expect("the round boundary is reached")
        .expect("the hook signals entry");

    // The steering submission persists its pending row, then pauses before its offer.
    let steering_harness = Arc::clone(&harness);
    let steering_identity = identity.clone();
    let steering_thread = std::thread::spawn(move || {
        let payload = json!({"text": "durable correction", "intentKind": "steering"});
        let submission = "submission:steer-pending-note";
        let receipt = match Backend::accept(
            steering_harness.as_ref(),
            &steering_identity,
            submission,
            &payload,
            None,
        )
        .expect("steering accepted")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("unexpected steering conflict"),
        };
        Backend::start_turn(
            steering_harness.as_ref(),
            &steering_identity,
            &receipt,
            submission,
            &payload,
        )
    });
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "the steering is saved before offer"
    );

    // Let the runner reach the next round: its flush adopts and drains the durable row while
    // the in-memory offer is still paused.
    release_tx.send(true).expect("release the hook");
    provider.wait_for_calls(2).await;
    seam.release();
    let steered = steering_thread
        .join()
        .expect("the steering thread joins")
        .expect("the steering submission succeeds")
        .expect("steering targets the running turn");
    assert_eq!(steered, turn_id, "steering targets the running turn");

    provider.wait_for_calls(3).await;
    let requests = provider.requests();
    let first_wait = wait_tool_results(&requests[2]);
    assert!(
        first_wait
            .iter()
            .any(|text| text.contains("wait ended: timeout")),
        "an already adopted steering generation must not wake the next wait: {first_wait:?}"
    );

    // A genuinely new generation still wakes the next wait immediately.
    let new_payload = json!({"text": "new generation correction", "intentKind": "steering"});
    let submission = "submission:steer-pending-new";
    let new_receipt =
        match Backend::accept(harness.as_ref(), &identity, submission, &new_payload, None)
            .expect("new steering accepted")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("unexpected new steering conflict"),
        };
    let targeted = Backend::start_turn(
        harness.as_ref(),
        &identity,
        &new_receipt,
        submission,
        &new_payload,
    )
    .expect("new steering starts")
    .expect("new steering targets the turn");
    assert_eq!(targeted, turn_id);

    let terminal = tokio::time::timeout(Duration::from_secs(20), async {
        loop {
            let event = events_rx.recv().await.expect("fanout stays open");
            if event.category == Category::TurnTerminal {
                return event;
            }
        }
    })
    .await
    .expect("the turn terminates");
    assert!(
        matches!(
            terminal.payload["terminalState"].as_str(),
            Some("completed" | "delivered_unverified")
        ),
        "the turn delivered: {}",
        terminal.payload
    );
    let requests = provider.requests();
    let final_request = requests.last().expect("final request");
    let final_wait = wait_tool_results(final_request);
    assert!(
        final_wait
            .iter()
            .any(|text| text.contains("wait ended: steer")),
        "a new steering generation wakes the wait: {final_wait:?}"
    );
    assert!(
        final_request
            .messages
            .iter()
            .any(|message| message.text.contains("new generation correction")),
        "the new steering reaches the next request"
    );
    drop(seam);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn observer_registration_snapshot_does_not_double_count_the_first_offer() {
    let _turn = one_turn_at_a_time().await;
    let root = temp_root("harness-steer-observer-snapshot");
    let workspace = root.join("workspace");
    let provider = Arc::new(ObservingProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![
            ScriptedToolCall {
                name: "exec.start".to_string(),
                arguments: json!({"program": "ping", "args": ["-n", "30", "127.0.0.1"]}),
                delay_ms: None,
            },
            ScriptedToolCall {
                name: "wait".to_string(),
                arguments: json!({"timeoutMs": 250}),
                delay_ms: None,
            },
        ]),
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "wait".to_string(),
            arguments: json!({"timeoutMs": 30_000}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("steering acknowledged"),
    ])));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.profile_id = "profile:async-steer-observer-snapshot".to_string();
    let harness = Harness::open(config)
        .expect("harness opens")
        .with_workflow(ApprovalPolicy::Allow)
        .with_provider(provider.clone());
    let identity = harness
        .instance_identity()
        .with_turn("turn:async-steer-observer");
    let steering = Arc::new(SharedSteering::new());
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::clone(&steering) as Arc<dyn SteeringQueue>,
    };
    let seam = failpoint::arm(pet_loop::recovery::STEERING_AFTER_OBSERVER_REGISTRATION);
    let submission = "submission:async-steer-observer";
    let running = tokio::spawn({
        let harness = harness.clone();
        let identity = identity.clone();
        async move {
            harness
                .run_once(
                    identity,
                    submission,
                    &json!({"text": "wait for my steering"}),
                    control,
                )
                .await
        }
    });
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "the turn registers its observer before the initial snapshot"
    );

    // The first offer lands between observer registration and the initial snapshot.
    steering.push(steering_input_for(
        harness.store(),
        &identity,
        "submission:async-steer-observer-first",
        "first correction",
    ));
    seam.release();

    provider.wait_for_calls(2).await;
    let requests = provider.requests();
    let first_wait = wait_tool_results(&requests[1]);
    assert!(
        first_wait
            .iter()
            .any(|text| text.contains("wait ended: timeout")),
        "the first offer must be counted once and drained with its own generation: {first_wait:?}"
    );

    // A genuinely new generation still wakes the wait immediately.
    steering.push(steering_input_for(
        harness.store(),
        &identity,
        "submission:async-steer-observer-second",
        "second correction",
    ));
    let report = tokio::time::timeout(Duration::from_secs(20), running)
        .await
        .expect("the turn finishes")
        .expect("the turn task joins")
        .expect("the turn succeeds");
    assert!(
        matches!(
            report.terminal_state,
            pet_kernel::event::TerminalState::Completed
                | pet_kernel::event::TerminalState::DeliveredUnverified
        ),
        "the turn delivered: {:?}",
        report.terminal_state
    );
    let requests = provider.requests();
    let final_request = requests.last().expect("final request");
    let final_wait = wait_tool_results(final_request);
    assert!(
        final_wait
            .iter()
            .any(|text| text.contains("wait ended: steer")),
        "the second generation wakes the wait: {final_wait:?}"
    );
    assert!(
        final_request
            .messages
            .iter()
            .any(|message| message.text.contains("second correction")),
        "the new steering reaches the next request"
    );
    drop(seam);
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// projection availability: a failed lane read is not an empty lane, a stale
// computation does not overwrite a newer cache entry, and a writable child
// accepts each exec terminal it was shown
// ---------------------------------------------------------------------------

fn terminal_status(fixture: &TaskFixture, exec_id: &str) -> Option<String> {
    read_exec_branch(
        &fixture.store,
        &fixture.identity.session_id,
        &fixture.identity.branch_id,
    )
    .ok()?
    .facts
    .into_iter()
    .find(|fact| fact.task_id == exec_id)
    .map(|fact| fact.status)
}

/// Fails its first `remaining` lane reads and delegates after that. The request path and the
/// wait path each read once, so a count of two makes both observe the failure.
struct FailingReads {
    remaining: AtomicUsize,
}

impl BranchLaneReader for FailingReads {
    fn read(
        &self,
        store: &Store,
        session_id: &str,
        branch_id: &str,
    ) -> Result<BranchLanes, String> {
        if self.remaining.load(Ordering::SeqCst) > 0 {
            self.remaining.fetch_sub(1, Ordering::SeqCst);
            return Err("the lane query was interrupted".to_string());
        }
        Ok(BranchLanes {
            exec: read_exec_branch(store, session_id, branch_id)?,
            messages: read_task_branch(store, session_id, branch_id)?,
        })
    }
}

/// Captures its lanes, then holds the first read until the test releases it: the old, slow
/// computation whose result must not replace a newer cache entry.
struct BlockingFirstRead {
    first: AtomicBool,
    entered: std::sync::mpsc::Sender<()>,
    release: Mutex<std::sync::mpsc::Receiver<()>>,
}

impl BranchLaneReader for BlockingFirstRead {
    fn read(
        &self,
        store: &Store,
        session_id: &str,
        branch_id: &str,
    ) -> Result<BranchLanes, String> {
        let lanes = BranchLanes {
            exec: read_exec_branch(store, session_id, branch_id)?,
            messages: read_task_branch(store, session_id, branch_id)?,
        };
        if !self.first.swap(true, Ordering::SeqCst) {
            let _ = self.entered.send(());
            let gate = self.release.lock().expect("release gate");
            let _ = gate.recv();
        }
        Ok(lanes)
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_failed_lane_read_is_reported_not_cached_and_recovers_without_a_new_event() {
    let fixture = TaskFixture::new("lane-failure");
    let fixture = fixture.with_lane_reader(Arc::new(FailingReads {
        remaining: AtomicUsize::new(2),
    }));
    let exec_id = start_exec(&fixture, quick_program()).await;
    wait_until(
        || terminal_status(&fixture, &exec_id).is_some(),
        "the exec terminal fact",
    )
    .await;

    // The read failed: the block says so, and offers nothing to accept.
    let (text, refs) = fixture
        .pending("turn:parent")
        .expect("a failed read is reported instead of going silent");
    assert!(text.contains("temporarily unavailable"), "{text}");
    assert!(
        text.contains("interrupted"),
        "the diagnostic names the failure: {text}"
    );
    assert!(
        refs.is_empty(),
        "a failed read offers no receipt to accept: {refs:?}"
    );

    // `wait` answers with an explicit failure, not Idle ("nothing running") or Unknown.
    let execution = fixture
        .wait(json!({"timeoutMs": 5_000}), CancelToken::new())
        .await;
    assert_eq!(
        execution.outcome,
        Outcome::NotStarted,
        "an unreadable projection is a failure, not a completion: {}",
        execution.summary
    );
    assert_eq!(execution.error_class, Some(ErrorClass::InternalError));
    assert!(
        execution.summary.contains("async inputs unavailable"),
        "{}",
        execution.summary
    );
    let details = execution.details.expect("details");
    assert_eq!(details["reason"], json!("unavailable"), "{details}");
    assert_eq!(details["consumesResult"], json!(false), "{details}");

    // No event was published in between: recovery must be visible on the very next read.
    let (text, refs) = fixture
        .pending("turn:parent")
        .expect("the recovered projection reads the same watermark again");
    assert!(text.contains(&exec_id), "{text}");
    assert!(text.contains("completed"), "{text}");
    assert_eq!(refs, vec![format!("exec:{exec_id}@1")]);

    let execution = fixture
        .wait(
            json!({"taskId": exec_id, "timeoutMs": 5_000}),
            CancelToken::new(),
        )
        .await;
    let details = execution.details.expect("details");
    assert_eq!(details["reason"], json!("result"), "{details}");
    assert_eq!(details["kind"], json!("exec"), "{details}");
    assert_eq!(details["taskId"], json!(exec_id), "{details}");

    fixture.accept("turn:parent", &refs);
    assert!(
        fixture.pending("turn:parent").is_none(),
        "acceptance still happens through the normal receipt path"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_old_projection_computation_does_not_replace_a_newer_cache_entry() {
    let fixture = TaskFixture::new("lane-stale-cache");
    let (entered_tx, entered_rx) = std::sync::mpsc::channel();
    let (release_tx, release_rx) = std::sync::mpsc::channel();
    let fixture = fixture.with_lane_reader(Arc::new(BlockingFirstRead {
        first: AtomicBool::new(false),
        entered: entered_tx,
        release: Mutex::new(release_rx),
    }));

    let first_exec = start_exec(&fixture, quick_program()).await;
    wait_until(
        || terminal_status(&fixture, &first_exec).is_some(),
        "the first exec terminal",
    )
    .await;

    // A slow read starts at the current watermark and holds its already-captured lanes.
    let slow = {
        let inputs = Arc::clone(&fixture.inputs);
        let scope = fixture.scope("turn:parent");
        std::thread::spawn(move || ChildResultSource::adopted_for_turn(&*inputs, &scope))
    };
    entered_rx
        .recv_timeout(Duration::from_secs(10))
        .expect("the slow read starts");

    // A newer fact lands while that computation is still running, and a newer read caches it.
    let second_exec = start_exec(&fixture, quick_program()).await;
    wait_until(
        || terminal_status(&fixture, &second_exec).is_some(),
        "the second exec terminal",
    )
    .await;
    let (fresh, _) = fixture
        .pending("turn:parent")
        .expect("the newer projection is readable");
    assert!(fresh.contains(&second_exec), "{fresh}");

    release_tx.send(()).expect("release the slow read");
    let stale = slow
        .join()
        .expect("the slow read joins")
        .expect("its projection");
    assert!(
        stale.text.contains(&second_exec),
        "a result from an older watermark must not overwrite the newer cache: {}",
        stale.text
    );
    let (after, refs) = fixture
        .pending("turn:parent")
        .expect("the newer entry is still cached");
    assert!(after.contains(&second_exec), "{after}");
    assert!(after.contains(&first_exec), "{after}");
    assert_eq!(refs.len(), 2, "both terminals are offered once: {refs:?}");
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// ledger seeds: children, results and exec terminals written straight to the
// store, so a wait's answer is decided by what the branch received and not by
// wall-clock racing between two child runners
// ---------------------------------------------------------------------------

const SEED_AT: &str = "2026-12-21T00:01:00.000Z";

fn seed_child_row(store: &Store, task_id: &str, turn: &str, state: &str) {
    store
        .record_turn_start(&identity().with_turn(turn), turn, None)
        .expect("the turn is recorded");
    store
        .task_record_spawn(TaskChildRow {
            task_id: task_id.to_string(),
            parent_turn_id: turn.to_string(),
            parent_session_id: identity().session_id.clone(),
            child_session_id: format!("session:child:{task_id}"),
            workspace_mode: "read_only".to_string(),
            allowed_paths: Vec::new(),
            reserved_requests: 3,
            state: state.to_string(),
            created_at: SEED_AT.to_string(),
            updated_at: SEED_AT.to_string(),
            role_id: None,
            role_name: None,
            role_kind: None,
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
        .expect("child recorded");
}

fn result_row(
    task_id: &str,
    turn: &str,
    revision: u64,
    kind: &str,
    summary: &str,
) -> TaskResultRow {
    TaskResultRow {
        task_id: task_id.to_string(),
        parent_turn_id: turn.to_string(),
        result_revision: revision,
        kind: kind.to_string(),
        summary: summary.to_string(),
        result_ref: format!("task-result://{task_id}/{revision}"),
        artifact_refs: "[]".to_string(),
        verification_state: "unverified".to_string(),
        base_digest: String::new(),
        changed_paths: "[]".to_string(),
        requests_used: revision,
        recorded_at: SEED_AT.to_string(),
        consumed_at: None,
        merge_committed_at: None,
        merge_claim_at: None,
    }
}

/// Settles one run of a seeded child, which is how a real settlement publishes the
/// `task_result` lane record the wait orders by.
fn seed_result(
    store: &Store,
    task_id: &str,
    turn: &str,
    generation: u64,
    kind: &str,
    summary: &str,
) {
    store
        .task_settle_run(
            task_id,
            generation,
            "settled",
            result_row(task_id, turn, generation, kind, summary),
            SEED_AT,
        )
        .expect("settlement");
}

fn seed_exec_terminal(store: &Store, identity: &Identity, task_id: &str, status: &'static str) {
    let journal = StoreBackgroundJournal::new(store.clone());
    let revision = journal
        .started(&ExecStartRecord {
            identity: identity.clone(),
            task_id: task_id.to_string(),
            program: "worker".to_string(),
            args: Vec::new(),
            cwd: std::env::temp_dir().display().to_string(),
        })
        .expect("exec started")
        .revision;
    journal
        .ended(&ExecEndedRecord {
            identity: identity.clone(),
            task_id: task_id.to_string(),
            revision,
            program: "worker".to_string(),
            status,
            exit_code: Some(0),
            stop_reason: None,
            stdout_ref: None,
            stderr_ref: None,
        })
        .expect("exec ended");
}

/// One published user record on `branch`: the anchor a fork cut names.
fn seed_user_event(store: &Store, branch: &str, turn: &str, label: &str, text: &str) -> String {
    let blob = store.put_blob(text.as_bytes()).expect("blob");
    let identity = identity_on(branch, turn);
    let payload = json!({
        "submissionId": format!("submission:{label}"),
        "acceptanceReceiptRef": format!("receipt:{label}"),
        "intentKind": "user_message",
        "sourceKind": "ui",
        "payloadDigest": pet_kernel::canonical::payload_digest(&json!({"text": text})).expect("digest"),
        "canonicalizationVersion": "g1-cjson-v1",
        "contentRef": {
            "blobId": format!("blob:{}", blob.digest),
            "digest": blob.digest,
            "totalBytes": blob.total_bytes,
            "preview": text.chars().take(40).collect::<String>(),
            "durability": "fsynced",
            "reachable": true,
        },
    });
    let written = store
        .append_events(vec![NewEvent::new(
            format!("event:{label}-user"),
            Category::UserIntent,
            &identity,
            payload,
        )])
        .expect("user event");
    let last = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    store
        .publish_through(&identity.session_id, branch, last)
        .expect("publish user event");
    written[0].event_id.clone()
}

fn record_fork(store: &Store, parent: &str, child: &str, turn: &str, anchor: &str) {
    let event_id = format!("event:fork-{}", child.replace(':', "-"));
    store
        .record_branch_fork(BranchForkRequest::recall(
            &identity_on(parent, turn),
            event_id,
            child,
            turn,
            anchor,
        ))
        .expect("fork recorded");
}

fn identity_on(branch: &str, turn: &str) -> Identity {
    Identity::new(
        "profile:async-wait",
        "instance:async-wait",
        1,
        "backend:local-harness",
        "session:wait",
        branch,
    )
    .with_turn(turn)
}

fn branch_identity(branch: &str, turn: &str) -> Identity {
    identity_on(branch, turn)
}

// ---------------------------------------------------------------------------
// wait(any): the earliest eligible receipt the branch received, not the oldest
// child and not the first lane the code happens to check
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn wait_any_returns_the_earliest_receipt_not_the_oldest_child() {
    let fixture = TaskFixture::new("any-reverse-order");
    seed_child_row(&fixture.store, "task:first", "turn:parent", "running");
    seed_child_row(&fixture.store, "task:second", "turn:parent", "running");
    // The second child was created later and finished first: the receipts arrive in
    // reverse creation order, which is the only order the parent branch recorded.
    seed_result(
        &fixture.store,
        "task:second",
        "turn:parent",
        1,
        "committed",
        "the second child finished first",
    );
    seed_result(
        &fixture.store,
        "task:first",
        "turn:parent",
        1,
        "committed",
        "the first child finished second",
    );

    let execution = fixture
        .wait(json!({"timeoutMs": 2_000}), CancelToken::new())
        .await;
    let details = execution.details.expect("details");
    assert_eq!(
        details["taskId"],
        json!("task:second"),
        "the earliest receipt wins, not the oldest child: {details}"
    );
    assert_eq!(details["receipt"], json!("task:second@1"), "{details}");
    assert_eq!(details["status"], json!("committed"), "{details}");
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn wait_any_orders_receipts_across_the_exec_and_task_lanes() {
    // The exec terminal lands first, the child result second: the wait must return the
    // terminal even though the task lane is checked first by the code.
    let fixture = TaskFixture::new("any-exec-first");
    seed_exec_terminal(&fixture.store, &fixture.identity, "bg-early", "completed");
    seed_child_row(&fixture.store, "task:late", "turn:parent", "running");
    seed_result(
        &fixture.store,
        "task:late",
        "turn:parent",
        1,
        "committed",
        "the child finished after the process",
    );

    let execution = fixture
        .wait(json!({"timeoutMs": 2_000}), CancelToken::new())
        .await;
    let details = execution.details.expect("details");
    assert_eq!(details["kind"], json!("exec"), "{details}");
    assert_eq!(details["taskId"], json!("bg-early"), "{details}");
    assert_eq!(details["receipt"], json!("exec:bg-early@1"), "{details}");
    fixture.cleanup();

    // The other direction: a child result that landed first stays the answer.
    let fixture = TaskFixture::new("any-task-first");
    seed_child_row(&fixture.store, "task:early", "turn:parent", "running");
    seed_result(
        &fixture.store,
        "task:early",
        "turn:parent",
        1,
        "committed",
        "the child finished before the process",
    );
    seed_exec_terminal(&fixture.store, &fixture.identity, "bg-late", "completed");

    let execution = fixture
        .wait(json!({"timeoutMs": 2_000}), CancelToken::new())
        .await;
    let details = execution.details.expect("details");
    assert_eq!(details["kind"], json!("task"), "{details}");
    assert_eq!(details["taskId"], json!("task:early"), "{details}");
    assert_eq!(details["receipt"], json!("task:early@1"), "{details}");
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_resumed_child_never_shadows_its_older_unaccepted_receipt() {
    let fixture = TaskFixture::new("resume-revisions");
    seed_child_row(&fixture.store, "task:resume", "turn:parent", "running");
    seed_result(
        &fixture.store,
        "task:resume",
        "turn:parent",
        1,
        "committed",
        "revision one is still unread",
    );
    assert_eq!(
        fixture
            .store
            .task_begin_run("task:resume", 1, "2026-12-21T00:02:00.000Z")
            .expect("second run admitted"),
        Some(2),
        "the child is running its second revision"
    );

    let execution = fixture
        .wait(json!({"timeoutMs": 2_000}), CancelToken::new())
        .await;
    let details = execution.details.expect("details");
    assert_eq!(
        details["taskId"],
        json!("task:resume"),
        "a running second revision must not hide the unread first one: {details}"
    );
    assert_eq!(details["receipt"], json!("task:resume@1"), "{details}");

    // The second run ends as a cancellation: the unread first revision is still the fact.
    seed_result(
        &fixture.store,
        "task:resume",
        "turn:parent",
        2,
        "cancelled",
        "revision two was cancelled",
    );
    let execution = fixture
        .wait(json!({"timeoutMs": 500}), CancelToken::new())
        .await;
    let details = execution.details.expect("details");
    assert_eq!(
        details["receipt"],
        json!("task:resume@1"),
        "a cancelled newer revision must not swallow the unread older one: {details}"
    );
    let named = fixture
        .wait(
            json!({"taskId": "task:resume", "timeoutMs": 500}),
            CancelToken::new(),
        )
        .await;
    let details = named.details.expect("details");
    assert_eq!(
        details["receipt"],
        json!("task:resume@1"),
        "the named wait reports the same unread receipt: {details}"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// visibility: a fork declaration and a history clear change what a branch can
// see even when the branch's own watermark never moves
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_child_branch_read_before_its_fork_still_sees_the_inherited_lanes() {
    let fixture = TaskFixture::new("fork-after-read");
    seed_child_row(&fixture.store, "task:inherit", "turn:t1", "running");
    seed_result(
        &fixture.store,
        "task:inherit",
        "turn:t1",
        1,
        "committed",
        "inherited child result",
    );
    seed_exec_terminal(&fixture.store, &fixture.identity, "bg-inherit", "completed");
    let anchor = seed_user_event(&fixture.store, "branch:main", "turn:t1", "t1", "cut here");

    // Nothing exists on the child branch yet: reading it caches an empty projection and an
    // empty task adoption at its own watermark, which stays 0 for the whole test.
    let child = branch_identity("branch:empty", "turn:t2");
    assert!(
        fixture.pending_on(&child, "turn:t2").is_none(),
        "an unread forked branch has no lanes before its declaration is published"
    );

    record_fork(
        &fixture.store,
        "branch:main",
        "branch:empty",
        "turn:t1",
        &anchor,
    );
    assert_eq!(
        fixture
            .store
            .high_watermark(&child.session_id, "branch:empty")
            .expect("child watermark"),
        0,
        "the child branch itself never wrote a record"
    );

    let (text, refs) = fixture
        .pending_on(&child, "turn:t2")
        .expect("the inherited lanes appear after the fork declaration");
    assert!(text.contains("inherited child result"), "{text}");
    assert!(text.contains("bg-inherit"), "{text}");
    assert!(
        refs.contains(&"task:inherit@1".to_string()),
        "the inherited result is offered: {refs:?}"
    );
    assert!(
        refs.contains(&"exec:bg-inherit@1".to_string()),
        "the inherited exec terminal is offered: {refs:?}"
    );

    let execution = fixture
        .wait_as(&child, json!({"timeoutMs": 500}), CancelToken::new())
        .await;
    let details = execution.details.expect("details");
    assert_eq!(
        details["taskId"],
        json!("task:inherit"),
        "the wait orders the inherited lanes the branch received: {details}"
    );

    // Clearing the session's history through the fork anchor removes the inherited lane records
    // from what the branch may see; the child's own watermark is still 0, so only the
    // visibility coordinate can invalidate the cached projection. Eventized results follow the
    // same boundary: their old task index row must not resurrect a fact the event log no longer
    // exposes.
    fixture
        .store
        .invalidate_history_memory(&child, "clear")
        .expect("history cleared");
    assert!(
        fixture.pending_on(&child, "turn:t2").is_none(),
        "neither an inherited exec terminal nor an eventized task result survives the clear"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// cross-lane snapshot, legacy fallback, orphan and inherited result ordering
// ---------------------------------------------------------------------------

/// Holds its first lane read between the exec lane read and the message lane read, so the test
/// can publish an exec terminal and then a message while the projection is half-read.
struct CrossLaneBarrier {
    first: AtomicBool,
    entered: std::sync::mpsc::Sender<()>,
    release: Mutex<std::sync::mpsc::Receiver<()>>,
}

impl BranchLaneReader for CrossLaneBarrier {
    fn read(
        &self,
        store: &Store,
        session_id: &str,
        branch_id: &str,
    ) -> Result<BranchLanes, String> {
        if !self.first.swap(true, Ordering::SeqCst) {
            let exec = read_exec_branch(store, session_id, branch_id)?;
            let _ = self.entered.send(());
            let gate = self.release.lock().expect("release gate");
            let _ = gate.recv();
            let messages = read_task_branch(store, session_id, branch_id)?;
            return Ok(BranchLanes { exec, messages });
        }
        Ok(BranchLanes {
            exec: read_exec_branch(store, session_id, branch_id)?,
            messages: read_task_branch(store, session_id, branch_id)?,
        })
    }
}

fn seed_message_response(store: &Store, identity: &Identity, task_id: &str, summary: &str) {
    TaskMessages::new(store.clone())
        .response(&ResponseRecord {
            sender: identity.clone(),
            identity: identity.clone(),
            task_id: task_id.to_string(),
            run_generation: 1,
            response_kind: "finding".to_string(),
            summary: summary.to_string(),
            message: summary.to_string(),
            parent_turn_id: identity.turn_id.clone().unwrap_or_default(),
            operation_id: None,
        })
        .expect("message response is recorded");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_cross_lane_barrier_commit_is_redecided_instead_of_mixing_snapshots() {
    let fixture = TaskFixture::new("cross-lane-barrier");
    let (entered_tx, entered_rx) = std::sync::mpsc::channel();
    let (release_tx, release_rx) = std::sync::mpsc::channel();
    let fixture = fixture.with_lane_reader(Arc::new(CrossLaneBarrier {
        first: AtomicBool::new(false),
        entered: entered_tx,
        release: Mutex::new(release_rx),
    }));

    let inputs = Arc::clone(&fixture.inputs);
    let ctx = fixture.tool_context();
    let identity = fixture.identity.clone();
    let waiting = tokio::spawn(async move {
        let tool = WaitTool::new(inputs.async_inputs());
        let arguments = json!({"timeoutMs": 5_000});
        let prepared = tool.prepare(&arguments, &ctx).expect("wait prepares");
        let mut ctx = ctx;
        ctx.identity = identity.with_operation("operation:async-wait");
        tool.execute(&prepared, ctx, CancelToken::new()).await
    });
    entered_rx
        .recv_timeout(Duration::from_secs(10))
        .expect("the first lane read reaches the barrier");

    // E lands first, then T: a half-read projection could hold the message T without seeing the
    // earlier exec terminal E, a combination that never existed at any single instant.
    seed_exec_terminal(&fixture.store, &fixture.identity, "bg-early", "completed");
    seed_message_response(
        &fixture.store,
        &fixture.identity,
        "task:late-message",
        "a later finding",
    );
    release_tx.send(()).expect("release the lane read");

    let execution = tokio::time::timeout(Duration::from_secs(5), waiting)
        .await
        .expect("the wait ends")
        .expect("the wait task joins");
    let details = execution.details.expect("details");
    assert_eq!(
        details["kind"],
        json!("exec"),
        "the earlier exec completion must win over the later message: {details}"
    );
    assert_eq!(details["taskId"], json!("bg-early"), "{details}");
    assert_eq!(details["receipt"], json!("exec:bg-early@1"), "{details}");
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn wait_any_orders_two_legacy_results_ascending() {
    let fixture = TaskFixture::new("legacy-order");
    let legacy_turn = "turn:legacy";
    // Written before the turn row exists, so no lane record is produced: these are legacy rows.
    fixture
        .store
        .task_record_result(result_row(
            "task:legacy-a",
            legacy_turn,
            1,
            "committed",
            "legacy first",
        ))
        .expect("legacy result a");
    fixture
        .store
        .task_record_result(result_row(
            "task:legacy-b",
            legacy_turn,
            1,
            "committed",
            "legacy second",
        ))
        .expect("legacy result b");
    fixture
        .store
        .record_turn_start(&identity_on("branch:main", legacy_turn), legacy_turn, None)
        .expect("legacy turn row");

    let execution = fixture
        .wait(json!({"timeoutMs": 2_000}), CancelToken::new())
        .await;
    let details = execution.details.expect("details");
    assert_eq!(
        details["taskId"],
        json!("task:legacy-a"),
        "two legacy rows order ascending, not reversed by the fallback: {details}"
    );
    assert_eq!(details["receipt"], json!("task:legacy-a@1"), "{details}");
    fixture.cleanup();
}

fn seed_exec_start(store: &Store, identity: &Identity, task_id: &str) -> u64 {
    StoreBackgroundJournal::new(store.clone())
        .started(&ExecStartRecord {
            identity: identity.clone(),
            task_id: task_id.to_string(),
            program: "worker".to_string(),
            args: Vec::new(),
            cwd: std::env::temp_dir().display().to_string(),
        })
        .expect("exec started")
        .revision
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn wait_any_orders_an_inherited_orphan_by_its_inherited_start_position() {
    let fixture = TaskFixture::new("orphan-order");
    seed_exec_start(&fixture.store, &fixture.identity, "bg-inherited");
    let anchor = seed_user_event(&fixture.store, "branch:main", "turn:t1", "t1", "cut orphan");
    record_fork(
        &fixture.store,
        "branch:main",
        "branch:child",
        "turn:t1",
        &anchor,
    );

    let child = branch_identity("branch:child", "turn:t2");
    let journal = StoreBackgroundJournal::new(fixture.store.clone());
    let revision = journal
        .started(&ExecStartRecord {
            identity: child.clone(),
            task_id: "bg-later".to_string(),
            program: "worker".to_string(),
            args: Vec::new(),
            cwd: std::env::temp_dir().display().to_string(),
        })
        .expect("child exec started")
        .revision;
    journal
        .ended(&ExecEndedRecord {
            identity: child.clone(),
            task_id: "bg-later".to_string(),
            revision,
            program: "worker".to_string(),
            status: "completed",
            exit_code: Some(0),
            stop_reason: None,
            stdout_ref: None,
            stderr_ref: None,
        })
        .expect("child exec ended");

    let execution = fixture
        .wait_as(&child, json!({"timeoutMs": 2_000}), CancelToken::new())
        .await;
    let details = execution.details.expect("details");
    assert_eq!(
        details["taskId"],
        json!("bg-inherited"),
        "the orphan sits at its inherited start, before the later completion: {details}"
    );
    assert_eq!(details["status"], json!("unknown"), "{details}");
    assert_eq!(
        details["receipt"],
        json!("exec:bg-inherited@1"),
        "{details}"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_inherited_result_exact_row_is_readable_before_and_after_acceptance() {
    let fixture = TaskFixture::new("inherited-result-row");
    seed_child_row(&fixture.store, "task:inherit", "turn:t1", "running");
    seed_result(
        &fixture.store,
        "task:inherit",
        "turn:t1",
        1,
        "committed",
        "inherited child result",
    );
    let anchor = seed_user_event(&fixture.store, "branch:main", "turn:t1", "t1", "cut result");
    record_fork(
        &fixture.store,
        "branch:main",
        "branch:inherit",
        "turn:t1",
        &anchor,
    );
    let child = branch_identity("branch:inherit", "turn:t2");
    let result_ref = "task-result://task:inherit/1";

    let before = fixture
        .wait_as(
            &child,
            json!({"taskId": "task:inherit", "timeoutMs": 2_000}),
            CancelToken::new(),
        )
        .await;
    let details = before.details.expect("details before acceptance");
    assert_eq!(
        details["summary"],
        json!("inherited child result"),
        "{details}"
    );
    assert_eq!(details["references"], json!([result_ref]), "{details}");
    assert_eq!(details["receipt"], json!("task:inherit@1"), "{details}");

    fixture
        .store
        .task_accept_result_in_scope(
            &child.session_id,
            &child.branch_id,
            "turn:t2",
            "task:inherit",
            1,
            SEED_AT,
        )
        .expect("accept inherited result on the child branch");

    let after = fixture
        .wait_as(
            &child,
            json!({"taskId": "task:inherit", "timeoutMs": 2_000}),
            CancelToken::new(),
        )
        .await;
    let details = after.details.expect("details after acceptance");
    assert_eq!(
        details["summary"],
        json!("inherited child result"),
        "{details}"
    );
    assert_eq!(details["references"], json!([result_ref]), "{details}");
    assert_eq!(details["status"], json!("committed"), "{details}");
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// notifications are per parent scope: another session's child event wakes the
// waiter but does not make it re-read this scope's ledger
// ---------------------------------------------------------------------------

#[derive(Default)]
struct CountingReads {
    reads: Mutex<std::collections::HashMap<String, usize>>,
}

impl CountingReads {
    fn count(&self, branch_id: &str) -> usize {
        self.reads
            .lock()
            .expect("read counts")
            .get(branch_id)
            .copied()
            .unwrap_or(0)
    }
}

impl BranchLaneReader for CountingReads {
    fn read(
        &self,
        store: &Store,
        session_id: &str,
        branch_id: &str,
    ) -> Result<BranchLanes, String> {
        *self
            .reads
            .lock()
            .expect("read counts")
            .entry(branch_id.to_string())
            .or_default() += 1;
        Ok(BranchLanes {
            exec: read_exec_branch(store, session_id, branch_id)?,
            messages: read_task_branch(store, session_id, branch_id)?,
        })
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn another_scopes_child_event_does_not_reread_this_scope() {
    let fixture = TaskFixture::new("scope-partition");
    let other_session = "session:other";
    let other_turn = "turn:other";
    fixture
        .store
        .record_turn_start(
            &Identity::new(
                "profile:async-wait",
                "instance:async-wait",
                1,
                "backend:local-harness",
                other_session,
                "branch:other",
            )
            .with_turn(other_turn),
            other_turn,
            None,
        )
        .expect("the other turn is recorded");
    let other = Identity::new(
        "profile:async-wait",
        "instance:async-wait",
        1,
        "backend:local-harness",
        other_session,
        "branch:other",
    )
    .with_turn(other_turn);

    let watched = fixture.spawn_child("waiting on this scope").await;
    let unrelated = fixture
        .spawn_child_for(other_turn, other_session, "waiting on the other scope")
        .await;
    fixture.runner.wait_started(&watched).await;
    fixture.runner.wait_started(&unrelated).await;

    let reads = Arc::new(CountingReads::default());
    let fixture = fixture.with_lane_reader(Arc::clone(&reads) as Arc<dyn BranchLaneReader>);

    let waiting = {
        let inputs = Arc::clone(&fixture.inputs);
        let ctx = fixture.tool_context();
        let identity = other.clone();
        tokio::spawn(async move {
            let tool = WaitTool::new(inputs.async_inputs());
            let arguments = json!({"timeoutMs": 5_000});
            let prepared = tool.prepare(&arguments, &ctx).expect("prepare");
            let mut ctx = ctx;
            ctx.identity = identity.with_operation("operation:async-wait");
            tool.execute(&prepared, ctx, CancelToken::new()).await
        })
    };
    wait_until(
        || fixture.inputs.wait_ready_count() >= 1,
        "the other scope's first check and suspension",
    )
    .await;
    assert_eq!(reads.count("branch:other"), 1);
    fixture.store.reset_read_counts();
    let wakes_before = fixture.inputs.wait_rechecks();

    // The watched scope's child finishes: its notification reaches every waiter, including
    // the one on the other scope. Wait for the other waiter to finish processing that wake
    // (its recheck counter) instead of sleeping a fixed time and hoping.
    fixture
        .runner
        .finish(&watched, committed("this scope's result"));
    wait_until(
        || fixture.inputs.wait_rechecks() > wakes_before,
        "the other scope's waiter to process the unrelated notification",
    )
    .await;
    assert_eq!(
        reads.count("branch:other"),
        1,
        "an unrelated child event must not re-read this scope's lanes"
    );
    let counts = fixture.store.read_counts();
    assert_eq!(
        counts.event_rows, 0,
        "an unrelated wake must not decode this scope's lane events: {counts:?}"
    );
    assert_eq!(
        counts.task_rows, 0,
        "an unrelated wake must not materialise this scope's task rows: {counts:?}"
    );
    assert_eq!(
        counts.full_log_rows, 0,
        "an unrelated wake must not read this scope's whole log: {counts:?}"
    );
    assert!(
        counts.coordinate_queries > 0,
        "the unrelated wake was processed as a cheap coordinate check: {counts:?}"
    );
    assert!(!waiting.is_finished(), "the other scope is still waiting");

    // This scope's own fact still wakes it, and it re-reads exactly once for that change.
    let other_task = unrelated.clone();
    fixture
        .runner
        .finish(&other_task, committed("the other scope's result"));
    let execution = tokio::time::timeout(Duration::from_secs(5), waiting)
        .await
        .expect("the other scope's wait ends")
        .expect("task joins");
    let details = execution.details.expect("details");
    assert_eq!(
        details["taskId"],
        json!(other_task),
        "the other scope's own completion wakes it: {details}"
    );
    assert_eq!(
        reads.count("branch:other"),
        2,
        "one read per real change of this scope"
    );

    // The other half of the same rule, measured on the store's own counters: re-assembling a
    // request over an unchanged scope decodes no lane event and materialises no task row.
    assert!(
        fixture
            .pending_on(&other, other_turn)
            .is_some_and(|(text, _)| text.contains("the other scope's result")),
        "the other scope's result is still unread"
    );
    fixture.store.reset_read_counts();
    assert!(fixture.pending_on(&other, other_turn).is_some());
    let counts = fixture.store.read_counts();
    assert_eq!(
        counts.task_rows, 0,
        "a repeated request must not materialise task rows again: {counts:?}"
    );
    assert_eq!(
        counts.task_rows_returned, 0,
        "a repeated request must not return task rows again: {counts:?}"
    );
    assert_eq!(
        counts.event_rows, 0,
        "a repeated request must not decode lane events again: {counts:?}"
    );
    assert!(
        counts.coordinate_queries > 0,
        "the cached read still checks the branch coordinate: {counts:?}"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_filtered_out_task_row_is_still_counted_as_materialized() {
    let fixture = TaskFixture::new("materialized-count");
    seed_child_row(&fixture.store, "task:already", "turn:parent", "running");
    seed_result(
        &fixture.store,
        "task:already",
        "turn:parent",
        1,
        "committed",
        "already shown to the model",
    );
    fixture
        .store
        .task_accept_result_in_scope(
            &fixture.identity.session_id,
            &fixture.identity.branch_id,
            "turn:parent",
            "task:already",
            1,
            SEED_AT,
        )
        .expect("accept the result");

    fixture.store.reset_read_counts();
    let rows = fixture
        .store
        .task_results_unaccepted_in_scope(&fixture.identity.session_id, &fixture.identity.branch_id)
        .expect("unaccepted read");
    assert!(rows.is_empty(), "the accepted result is filtered out");
    let counts = fixture.store.read_counts();
    assert_eq!(
        counts.task_rows_returned, 0,
        "nothing was returned: {counts:?}"
    );
    assert!(
        counts.task_rows >= 1,
        "the accepted row was decoded and materialised before filtering, so it must be counted: {counts:?}"
    );
    assert!(
        counts.event_rows >= 1,
        "the lane record was decoded for that read: {counts:?}"
    );
    assert!(
        counts.coordinate_queries > 0,
        "the read resolved its branch visibility coordinate: {counts:?}"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// the steering epoch map is per scope, not per turn: short turns are reclaimed
// without losing a late real input
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn short_turns_reclaim_their_steering_epoch_without_losing_a_late_input() {
    let fixture = TaskFixture::new("steering-turn-map");
    seed_child_row(&fixture.store, "task:hold", "turn:parent", "running");

    for index in 0..6 {
        let turn = format!("turn:short-{index}");
        let short = fixture.identity.clone().with_turn(&turn);
        fixture.inputs.steering_arrived(&short);
        assert_eq!(
            fixture
                .wait_as(
                    &short,
                    json!({"taskId": "task:hold", "timeoutMs": 30}),
                    CancelToken::new()
                )
                .await
                .details
                .expect("details")["reason"],
            json!("user_steer"),
            "the turn sees its own arrival"
        );
        fixture.inputs.steering_drained(&short);
        assert_eq!(
            fixture.inputs.steering_epochs(),
            1,
            "six short turns must not leave six epochs behind (turn {index})"
        );
    }

    // A late arrival for a reclaimed turn is still a real input: the epoch is recreated
    // rather than the wake being lost.
    let newest = fixture.identity.clone().with_turn("turn:short-5");
    fixture.inputs.steering_arrived(&newest);
    let execution = fixture
        .wait_as(
            &newest,
            json!({"taskId": "task:hold", "timeoutMs": 200}),
            CancelToken::new(),
        )
        .await;
    assert_eq!(
        execution.details.expect("details")["reason"],
        json!("user_steer"),
        "a real input after a reclaimed epoch still wakes the turn"
    );
    fixture.cleanup();
}
