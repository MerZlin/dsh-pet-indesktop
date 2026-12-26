//! Parent <-> child task messages: durable guidance (`task.send`) and structured child
//! responses (`task.respond`) that travel through the same branch log and `AsyncInputs`
//! projection as task results and exec facts.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_harness::async_inputs::AsyncInputs;
use pet_harness::output_blob::StoreOutputBlob;
use pet_harness::task_messages::{
    read_task_branch, ChildResponseBinding, GuidanceRecord, GuidanceSource, ResponseRecord,
    TaskMessages,
};
use pet_harness::tasks::{
    ChildIdentity, ChildPlan, ChildRunContext, ChildRunOutcome, ChildRunner, ChildSpawnFacts,
    ParentScope, SpawnRequest, TaskBudget, TaskConfig, TaskControlBridge, TaskError,
    TaskRunnerParts, TaskService, TaskWiring, TurnChildRunner, WorkspaceMode,
};
use pet_harness::{Harness, HarnessConfig};
use pet_kernel::event::Category;
use pet_kernel::ports::{
    AsyncInputKind, AsyncInputSource, AsyncWaitReadiness, AsyncWaitSelector, BoxFut,
    ChildResultSource, ChildTurnScope, FinishReason, ModelCapabilities, ModelLimits,
    PermissionMode, Provider, ProviderError, ProviderOutcome, ProviderRequest, ProviderSink, Role,
    Tool, ToolContext, ToolExecution, ToolRegistry, Usage,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, RefusingBroker, ScriptedBroker,
    SharedSteering, TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
use pet_store::branch::BranchForkRequest;
use pet_store::{Activation, ConfigPatchRequest, NewEvent, Store, StoreOptions};
use pet_tools::background::{
    BackgroundJournal, BackgroundProcesses, ExecEndedRecord, ExecStartRecord,
};
use pet_tools::tasks::{TaskControl, TaskRespondCall, TaskSendCall, TaskSendReply};
use pet_tools::wait::WaitTool;

// ---------------------------------------------------------------------------
// fixture: real TaskService + store + ControlledRunner
// ---------------------------------------------------------------------------

struct ChildControl {
    release: tokio::sync::Semaphore,
    outcome: Mutex<Option<ChildRunOutcome>>,
    contexts: Mutex<Vec<ChildRunContext>>,
}

impl Default for ChildControl {
    fn default() -> ChildControl {
        ChildControl {
            release: tokio::sync::Semaphore::new(0),
            outcome: Mutex::new(None),
            contexts: Mutex::new(Vec::new()),
        }
    }
}

#[derive(Default)]
struct ControlledInner {
    controls: Mutex<HashMap<String, Arc<ChildControl>>>,
}

#[derive(Clone, Default)]
struct ControlledRunner {
    inner: Arc<ControlledInner>,
}

struct ControlledPlan {
    runner: ControlledRunner,
}

impl ControlledRunner {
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

    async fn wait_started(&self, task_id: &str, count: usize) {
        let started = Instant::now();
        while self.contexts(task_id).len() < count {
            if started.elapsed() > Duration::from_secs(10) {
                panic!("timed out waiting for run {count} of {task_id}");
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    }
}

async fn controlled_run(
    control: Arc<ChildControl>,
    ctx: ChildRunContext,
    cancel: CancelToken,
) -> ChildRunOutcome {
    control.contexts.lock().expect("contexts").push(ctx);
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
        Box::pin(controlled_run(control, ctx, cancel))
    }

    fn pin(&self, _facts: &ChildSpawnFacts) -> Result<Option<Box<dyn ChildPlan>>, TaskError> {
        // A controlled child still carries a resumable identity so resume moves the run
        // generation in the tests.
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
        Box::pin(controlled_run(control, ctx, cancel))
    }
}

struct ServiceFixture {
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
        "pet-task-messages-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn open_store(root: &Path, _label: &str) -> Store {
    Store::open(StoreOptions::new(
        root.join("store"),
        "profile:task-msg",
        "instance:task-msg",
        1,
    ))
    .expect("store opens")
}

fn parent_identity() -> Identity {
    Identity::new(
        "profile:task-msg",
        "instance:task-msg",
        1,
        "backend:local-harness",
        "session:parent",
        "branch:main",
    )
    .with_turn("turn:parent")
}

impl ServiceFixture {
    fn new(label: &str, max_children: usize) -> ServiceFixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        let store = open_store(&root, label);
        let identity = parent_identity();
        store
            .record_turn_start(&identity, "turn:parent", None)
            .expect("parent turn is recorded");
        let runner = Arc::new(ControlledRunner::default());
        let tasks = TaskService::new(
            TaskConfig::new(max_children),
            Arc::clone(&runner) as Arc<dyn ChildRunner>,
            root.join("tasks"),
        )
        .with_store(store.clone());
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
        ServiceFixture {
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
                mutation_id: "mutation:task-messages-snapshot".to_string(),
                activation: Activation::Applied,
            })
            .expect("connections snapshot written");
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
            identity: self
                .identity
                .clone()
                .with_operation("operation:task-messages"),
            workspace_root: self.workspace.clone(),
            permission_revision: 1,
            non_interactive: true,
            outside_workspace: false,
        }
    }

    async fn spawn(&self, instruction: &str) -> String {
        self.spawn_with_origin(instruction, Default::default(), None)
            .await
    }

    async fn spawn_with_origin(
        &self,
        instruction: &str,
        origin: pet_harness::tasks::TaskOrigin,
        role_id: Option<&str>,
    ) -> String {
        let parent = ParentScope::turn(
            "turn:parent",
            &self.identity.session_id,
            &self.workspace,
            16,
        );
        self.tasks
            .spawn(
                &parent,
                SpawnRequest {
                    task: instruction.to_string(),
                    workspace_mode: WorkspaceMode::ReadOnly,
                    allowed_paths: Vec::new(),
                    budget: TaskBudget::requests(6),
                    deadline_ms: None,
                    role_id: role_id.map(str::to_string),
                    detach: false,
                    origin,
                },
            )
            .await
            .expect("the child spawns")
            .task_id
    }

    fn send_call(
        &self,
        task_id: &str,
        message: &str,
        run_generation: Option<u64>,
        operation: &str,
    ) -> TaskSendCall {
        TaskSendCall {
            parent_turn_id: "turn:parent".to_string(),
            identity: self.identity.clone(),
            task_id: task_id.to_string(),
            message: message.to_string(),
            run_generation,
            operation_id: Some(operation.to_string()),
        }
    }

    fn send(
        &self,
        task_id: &str,
        message: &str,
        run_generation: Option<u64>,
        operation: &str,
    ) -> Result<TaskSendReply, String> {
        self.tasks
            .send_guidance(&self.send_call(task_id, message, run_generation, operation))
    }

    fn child_identity(&self, ctx: &ChildRunContext) -> Identity {
        let mut identity = self.identity.clone();
        identity.session_id = ctx.child_session_id.clone();
        identity.branch_id = ctx.child_branch_id.clone();
        identity.turn_id = None;
        identity.request_id = None;
        identity.operation_id = None;
        identity
    }

    fn respond_call(
        &self,
        ctx: &ChildRunContext,
        kind: &str,
        summary: &str,
        message: &str,
        operation: &str,
    ) -> TaskRespondCall {
        TaskRespondCall {
            kind: kind.to_string(),
            summary: summary.to_string(),
            message: message.to_string(),
            identity: self.child_identity(ctx),
            operation_id: Some(operation.to_string()),
        }
    }

    fn respond(
        &self,
        ctx: &ChildRunContext,
        kind: &str,
        summary: &str,
        message: &str,
        operation: &str,
    ) -> Result<pet_tools::tasks::TaskRespondReply, String> {
        let binding = ChildResponseBinding::of(ctx);
        self.tasks.respond_child(
            &binding,
            &self.respond_call(ctx, kind, summary, message, operation),
        )
    }

    fn pending(&self, turn: &str) -> Option<(String, Vec<String>)> {
        ChildResultSource::adopted_for_turn(&*self.inputs, &self.scope(turn))
            .map(|adoption| (adoption.text, adoption.refs))
    }

    fn accept(&self, turn: &str, refs: &[String]) {
        AsyncInputSource::accepted(&*self.inputs, &self.scope(turn), refs);
    }
}

fn committed(summary: &str) -> ChildRunOutcome {
    ChildRunOutcome {
        kind: pet_harness::tasks::ResultKind::Committed,
        summary: summary.to_string(),
        changed_paths: Vec::new(),
        artifact_refs: Vec::new(),
        verification_state: pet_harness::tasks::VerificationState::Unverified,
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

fn branch_events(store: &Store, session: &str, branch: &str) -> Vec<(String, Value, Category)> {
    store
        .canonical_history(session, branch, 0)
        .expect("canonical history")
        .events
        .into_iter()
        .map(|event| {
            let kind = event.payload["kind"].as_str().unwrap_or("").to_string();
            (kind, event.payload, event.category)
        })
        .collect()
}

// ---------------------------------------------------------------------------
// 1. bidirectional real ProviderRequest
// ---------------------------------------------------------------------------

const LIMITS: ModelLimits = ModelLimits {
    context_window: 131_072,
    max_output_tokens: 8_192,
};

struct MessageProvider {
    requests: Mutex<Vec<ProviderRequest>>,
    parent_calls: AtomicUsize,
    child_calls: AtomicUsize,
    child_first_seen: AtomicBool,
    child_first_notify: tokio::sync::Notify,
    send_done: AtomicBool,
    guidance_notify: tokio::sync::Notify,
}

impl MessageProvider {
    fn new() -> Arc<MessageProvider> {
        Arc::new(MessageProvider {
            requests: Mutex::new(Vec::new()),
            parent_calls: AtomicUsize::new(0),
            child_calls: AtomicUsize::new(0),
            child_first_seen: AtomicBool::new(false),
            child_first_notify: tokio::sync::Notify::new(),
            send_done: AtomicBool::new(false),
            guidance_notify: tokio::sync::Notify::new(),
        })
    }

    fn requests(&self) -> Vec<ProviderRequest> {
        self.requests.lock().expect("requests").clone()
    }

    fn record(&self, request: &ProviderRequest) {
        self.requests
            .lock()
            .expect("requests")
            .push(request.clone());
    }
}

impl Provider for MessageProvider {
    fn provider_id(&self) -> &str {
        "test-task-messages"
    }

    fn default_model_id(&self) -> &str {
        "test-task-messages-model"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(LIMITS)
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        Some(ModelCapabilities::declared(
            LIMITS,
            pet_kernel::ports::CapabilityState::Supported,
            pet_kernel::ports::CapabilityState::Supported,
            pet_kernel::ports::CapabilityState::Unknown,
        ))
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            self.record(&request);
            if cancel.is_cancelled() {
                return Err(ProviderError::cancelled());
            }
            let is_child = request.messages.iter().any(|message| {
                message.role == Role::System && message.text.contains("You are a child task")
            });
            if is_child {
                let call = self.child_calls.fetch_add(1, Ordering::SeqCst) + 1;
                if call == 1 {
                    self.child_first_seen.store(true, Ordering::SeqCst);
                    self.child_first_notify.notify_waiters();
                    while !self.send_done.load(Ordering::SeqCst) {
                        self.guidance_notify.notified().await;
                    }
                    return tool_turn(
                        sink,
                        "task.respond",
                        json!({
                            "kind": "blocker",
                            "summary": "schema missing",
                            "message": "the schema file is required"
                        }),
                    );
                }
                return text_turn(sink, "child done");
            }
            let call = self.parent_calls.fetch_add(1, Ordering::SeqCst) + 1;
            match call {
                1 => tool_turn(
                    sink,
                    "task.spawn",
                    json!({
                        "task": "inspect the schema and report",
                        "workspaceMode": "read_only",
                        "budget": {"modelRequests": 6}
                    }),
                ),
                2 => {
                    while !self.child_first_seen.load(Ordering::SeqCst) {
                        self.child_first_notify.notified().await;
                    }
                    let task_id = request
                        .messages
                        .iter()
                        .find_map(|message| {
                            (message.role == Role::Tool)
                                .then(|| extract_task_id(&message.text))
                                .flatten()
                        })
                        .expect("the spawn result names the task id");
                    tool_turn(
                        sink,
                        "task.send",
                        json!({
                            "taskId": task_id,
                            "message": "focus on the parser schema before answering"
                        }),
                    )
                }
                3 => {
                    self.send_done.store(true, Ordering::SeqCst);
                    self.guidance_notify.notify_waiters();
                    tool_turn(sink, "wait", json!({"timeoutMs": 10_000}))
                }
                _ => text_turn(sink, "parent handled the blocker"),
            }
        })
    }
}

fn extract_task_id(text: &str) -> Option<String> {
    let key = text.find("\"taskId\"")?;
    let rest = &text[key..];
    let colon = rest.find(':')?;
    let after = rest[colon + 1..].trim_start();
    let after = after.strip_prefix('"')?;
    let end = after.find('"')?;
    Some(after[..end].to_string())
}

fn tool_turn(
    sink: &mut dyn ProviderSink,
    name: &str,
    arguments: Value,
) -> Result<ProviderOutcome, ProviderError> {
    let draft = pet_kernel::ports::ToolCallDraft {
        call_index: 0,
        tool_name: name.to_string(),
        arguments,
    };
    sink.on_tool_call(draft.clone());
    sink.on_usage(Usage::reported(10, 5));
    Ok(ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(10, 5),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![draft],
        attempts: 1,
    })
}

fn text_turn(sink: &mut dyn ProviderSink, text: &str) -> Result<ProviderOutcome, ProviderError> {
    sink.on_text(text);
    sink.on_usage(Usage::reported(10, 5));
    Ok(ProviderOutcome {
        finish_reason: FinishReason::Stop,
        usage: Usage::reported(10, 5),
        text: text.to_string(),
        reasoning: String::new(),
        tool_calls: Vec::new(),
        attempts: 1,
    })
}

struct ProviderFixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    tasks: Arc<TaskService>,
    inputs: Arc<AsyncInputs>,
    provider: Arc<MessageProvider>,
    identity: Identity,
}

impl ProviderFixture {
    fn new(label: &str) -> ProviderFixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        let store = open_store(&root, label);
        let provider = MessageProvider::new();
        let holder: Arc<Mutex<Option<TaskRunnerParts>>> = Arc::new(Mutex::new(None));
        let child_runner = Arc::new(TurnChildRunner::new(Arc::clone(&holder)));
        let tasks = TaskService::new(
            TaskConfig::new(2),
            child_runner as Arc<dyn ChildRunner>,
            root.join("tasks"),
        )
        .with_store(store.clone());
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
        let child_workspace = workspace.clone();
        let child_provider: Arc<dyn Provider> = provider.clone();
        let provider_id = provider.provider_id().to_string();
        let model_id = provider.default_model_id().to_string();
        let mut child_loop = LoopConfig {
            provider_id,
            model_id,
            interactive: false,
            ui_available: false,
            mode: PermissionMode::Yolo,
            max_output_tokens: Some(256),
            system_prompt: format!("Workspace root: {}", child_workspace.display()),
            ..LoopConfig::default()
        };
        child_loop.budget.max_model_requests = Some(20);
        child_loop.budget.max_wall_clock_ms = 60_000;
        child_loop.wall_clock_explicit = true;
        let tools_factory: Arc<dyn Fn(&Path) -> ToolRegistry + Send + Sync> =
            Arc::new(move |workspace: &Path| {
                pet_tools::registry_with_host(workspace, pet_tools::HostWiring::default())
            });
        *holder.lock().expect("holder") = Some(TaskRunnerParts {
            live_policy: None,
            store: store.clone(),
            provider: child_provider,
            policy: PolicyConfig::for_workspace(&child_workspace.display().to_string(), 1),
            loop_config: child_loop,
            verifier: Arc::new(ProcessVerifier::new()),
            approvals: Arc::new(RefusingBroker),
            display: None,
            tools: tools_factory,
            context_memory: None,
            request_observer: None,
        });
        let identity = Identity::new(
            "profile:task-msg",
            "instance:task-msg",
            1,
            "backend:local-harness",
            "session:parent",
            "branch:main",
        )
        .with_turn("turn:parent");
        ProviderFixture {
            root,
            workspace,
            store,
            tasks,
            inputs,
            provider,
            identity,
        }
    }

    fn parent_runner(&self) -> TurnRunner {
        let control: Arc<dyn TaskControl> = Arc::new(TaskControlBridge::new(
            Arc::clone(&self.tasks),
            TaskWiring::default(),
        ));
        let background = Arc::new(BackgroundProcesses::new());
        background.set_output_blob(Arc::new(StoreOutputBlob(self.store.clone())));
        background.set_journal(Arc::new(
            pet_harness::background_journal::StoreBackgroundJournal::new(self.store.clone()),
        ));
        let tools = pet_tools::registry_with_host(
            &self.workspace,
            pet_tools::HostWiring {
                tasks: Some(control),
                background: Some(background),
                async_inputs: Some(self.inputs.async_inputs()),
                ..Default::default()
            },
        );
        let mut config = LoopConfig {
            provider_id: self.provider.provider_id().to_string(),
            model_id: self.provider.default_model_id().to_string(),
            interactive: false,
            ui_available: false,
            mode: PermissionMode::Yolo,
            max_output_tokens: Some(256),
            system_prompt: format!("Workspace root: {}", self.workspace.display()),
            ..LoopConfig::default()
        };
        config.budget.max_model_requests = Some(20);
        config.budget.max_wall_clock_ms = 60_000;
        config.wall_clock_explicit = true;
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            tools,
            PolicyConfig::for_workspace(&self.workspace.display().to_string(), 1),
            Arc::new(ProcessVerifier::new()),
            config,
        )
        .with_child_results(self.inputs.child_results())
        .with_async_inputs(self.inputs.async_inputs())
    }

    fn request(&self, text: &str) -> TurnRequest {
        let payload = json!({"text": text});
        let dedup = DedupKey::from_identity(&self.identity, "submission:parent-1");
        let receipt = match self
            .store
            .accept_submission(&dedup, &payload, "receipt:parent-1", None)
            .expect("accept submission")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("submission conflict"),
        };
        TurnRequest {
            identity: self.identity.clone(),
            submission_id: "submission:parent-1".to_string(),
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: text.to_string(),
            verification: None,
            attachments: Vec::new(),
        }
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn bidirectional_real_provider_requests_carry_guidance_and_response() {
    let fixture = ProviderFixture::new("bidirectional");
    fixture
        .tasks
        .begin_turn("turn:parent", &fixture.workspace, Some(20))
        .expect("the parent request ledger starts");
    let runner = fixture.parent_runner();
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    let report = tokio::time::timeout(
        Duration::from_secs(30),
        runner.run_turn(fixture.request("please delegate and coordinate"), control),
    )
    .await
    .expect("the parent turn finishes in time")
    .expect("the parent turn succeeds");
    assert!(!report.answer.trim().is_empty(), "parent delivered");

    let requests = fixture.provider.requests();
    let child_requests: Vec<&ProviderRequest> = requests
        .iter()
        .filter(|request| {
            request.messages.iter().any(|message| {
                message.role == Role::System && message.text.contains("You are a child task")
            })
        })
        .collect();
    assert!(
        child_requests.len() >= 2,
        "the child made at least two provider requests: {child_requests:#?}"
    );
    let child_texts = |request: &ProviderRequest| -> String {
        request
            .messages
            .iter()
            .map(|message| message.text.as_str())
            .collect::<Vec<_>>()
            .join("\n---\n")
    };
    let first_child = child_texts(child_requests[0]);
    assert!(
        !first_child.contains("focus on the parser schema"),
        "the first child request was built before the guidance: {first_child}"
    );
    let second_child = child_texts(child_requests[1]);
    assert!(
        second_child.contains("focus on the parser schema before answering"),
        "the next safe model boundary carries the guidance: {second_child}"
    );
    assert!(
        second_child.contains("coordinator") && second_child.contains("integration"),
        "the guidance names its source: {second_child}"
    );
    assert!(
        second_child.contains("not a new user request"),
        "the guidance must not pose as a user message: {second_child}"
    );
    let child_tools: Vec<String> = child_requests[0]
        .tools
        .iter()
        .map(|tool| tool.name.clone())
        .collect();
    assert!(
        child_tools.iter().any(|name| name == "task.respond"),
        "the child is offered task.respond: {child_tools:?}"
    );
    for forbidden in [
        "task.spawn",
        "task.send",
        "task.cancel",
        "user.ask",
        "plan.update",
    ] {
        assert!(
            !child_tools.iter().any(|name| name == forbidden),
            "{forbidden} must not be offered to a read-only child: {child_tools:?}"
        );
    }

    let parent_requests: Vec<&ProviderRequest> = requests
        .iter()
        .filter(|request| {
            !request.messages.iter().any(|message| {
                message.role == Role::System && message.text.contains("You are a child task")
            })
        })
        .collect();
    let parent_tools: Vec<String> = parent_requests[0]
        .tools
        .iter()
        .map(|tool| tool.name.clone())
        .collect();
    assert!(
        parent_tools.iter().any(|name| name == "task.send"),
        "the parent is offered task.send: {parent_tools:?}"
    );
    let wait_result_request = parent_requests
        .iter()
        .find(|request| {
            request.messages.iter().any(|message| {
                message.role == Role::Tool
                    && message.text.contains("wait ended:")
                    && message.text.contains("blocker")
            })
        })
        .expect("the parent's wait tool result reports the blocker wake");
    let after_wait = child_texts(wait_result_request).contains("the schema file is required");
    assert!(
        after_wait,
        "the parent request after wait carries the blocker response: {}",
        child_texts(wait_result_request)
    );
    let parent_text = child_texts(wait_result_request);
    assert!(
        parent_text.contains("blocker") && parent_text.contains("subagent"),
        "the response names its kind and source: {parent_text}"
    );
    assert!(
        parent_text.contains("not a final task result") || parent_text.contains("not user"),
        "the response is distinguished from a final task result and user message: {parent_text}"
    );
    assert!(
        parent_requests.iter().enumerate().all(|(index, request)| {
            index == 0
                || !child_texts(request).contains("the schema file is required")
                || request.messages.iter().any(|message| {
                    message.role == Role::Tool && message.text.contains("wait ended:")
                })
        }),
        "the response first reaches the parent after the wait wake"
    );

    // Durable truth: one guidance, one response, accepted after the successful answers.
    let guidance_event = fixture
        .store
        .read_events_of_category(Category::Branch)
        .expect("branch events")
        .into_iter()
        .find(|event| event.payload["kind"].as_str() == Some("task_guidance"))
        .expect("a durable guidance record exists");
    let child_state = read_task_branch(
        &fixture.store,
        &guidance_event.identity.session_id,
        &guidance_event.identity.branch_id,
    )
    .expect("child branch messages");
    let guidance_events: Vec<Value> = fixture
        .store
        .read_events_of_category(Category::Branch)
        .expect("branch events")
        .into_iter()
        .filter(|event| event.payload["kind"].as_str() == Some("task_guidance"))
        .map(|event| event.payload)
        .collect();
    assert_eq!(guidance_events.len(), 1, "one durable guidance record");
    assert_eq!(guidance_events[0]["sourceKind"], json!("integration"));
    assert_eq!(guidance_events[0]["source"], json!("coordinator"));
    assert!(
        child_state.guidance[0].accepted,
        "the child's successful answer accepted the guidance"
    );
    let parent_state = read_task_branch(&fixture.store, "session:parent", "branch:main")
        .expect("parent branch messages");
    assert!(
        parent_state
            .responses
            .iter()
            .all(|response| response.accepted),
        "the parent's successful answer accepted the response"
    );
    assert!(
        !fixture
            .store
            .read_events_of_category(Category::UserIntent)
            .expect("user intents")
            .iter()
            .any(|event| {
                event.identity.session_id.starts_with("session:parent--")
                    && (event.payload["sourceKind"] == json!("ui")
                        || event.payload["intentKind"] == json!("steering"))
            }),
        "machine guidance must not appear as user steering in the child branch"
    );
    let response_events: Vec<Value> = fixture
        .store
        .read_events_of_category(Category::Branch)
        .expect("branch events")
        .into_iter()
        .filter(|event| event.payload["kind"].as_str() == Some("task_response"))
        .map(|event| event.payload)
        .collect();
    assert_eq!(response_events.len(), 1, "one durable response record");
    assert_eq!(response_events[0]["responseKind"], json!("blocker"));
    assert_eq!(response_events[0]["sourceKind"], json!("integration"));
    assert_eq!(response_events[0]["source"], json!("subagent"));
    let accepted_responses = fixture
        .store
        .read_events_of_category(Category::Branch)
        .expect("branch events")
        .into_iter()
        .filter(|event| event.payload["kind"].as_str() == Some("task_response_accepted"))
        .count();
    assert_eq!(
        accepted_responses, 1,
        "the successful parent answer accepted the response once"
    );
    let accepted_guidance = fixture
        .store
        .read_events_of_category(Category::Branch)
        .expect("branch events")
        .into_iter()
        .filter(|event| event.payload["kind"].as_str() == Some("task_guidance_accepted"))
        .count();
    assert_eq!(
        accepted_guidance, 1,
        "the successful child answer accepted the guidance once"
    );
    let scope = ChildTurnScope {
        session_id: "session:parent".to_string(),
        branch_id: "branch:main".to_string(),
        turn_id: "turn:parent".to_string(),
    };
    let remaining = ChildResultSource::adopted_for_turn(&*fixture.inputs, &scope)
        .map(|adoption| adoption.text)
        .unwrap_or_default();
    assert!(
        !remaining.contains("the schema file is required"),
        "an accepted response is not offered again: {remaining}"
    );
    let _ = fixture.root;
}

// ---------------------------------------------------------------------------
// 2. generation and terminal-state rejection for task.send
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn task_send_rejects_settled_queued_and_stale_generation() {
    let fixture = ServiceFixture::new("send-generation", 1);
    fixture.enable_resume_snapshot();
    let first = fixture.spawn("first job").await;
    fixture.runner.wait_started(&first, 1).await;
    let ctx1 = fixture.runner.contexts(&first)[0].clone();
    assert_eq!(ctx1.run_generation, 1);

    let sent = fixture
        .send(&first, "first guidance", None, "op:g1")
        .expect("guidance reaches the running child");
    assert_eq!(sent.run_generation, 1);
    assert_eq!(
        read_task_branch(
            &fixture.store,
            &ctx1.child_session_id,
            &ctx1.child_branch_id
        )
        .expect("child branch")
        .guidance
        .len(),
        1
    );

    let second = fixture.spawn("queued job").await;
    let queued_err = fixture
        .send(&second, "guidance for queued", None, "op:queued")
        .expect_err("a queued child is not running");
    assert!(
        queued_err.contains("queued") || queued_err.contains("running"),
        "the refusal names the phase: {queued_err}"
    );

    fixture.runner.finish(&first, committed("first done"));
    wait_until(
        || {
            fixture
                .tasks
                .child(&first)
                .is_some_and(|child| child.phase.is_terminal())
        },
        "first child settles",
    )
    .await;
    let ended_err = fixture
        .send(&first, "after the end", None, "op:ended")
        .expect_err("a settled child is not running");
    assert!(
        ended_err.contains("settled") || ended_err.contains("running"),
        "the refusal names the terminal phase: {ended_err}"
    );
    assert_eq!(
        read_task_branch(
            &fixture.store,
            &ctx1.child_session_id,
            &ctx1.child_branch_id
        )
        .expect("child branch")
        .guidance
        .len(),
        1,
        "a refused send writes nothing"
    );

    // Free the one slot held by the queued sibling so the resumed run can be admitted.
    fixture.runner.wait_started(&second, 1).await;
    fixture.runner.finish(&second, committed("queued job done"));
    wait_until(
        || {
            fixture
                .tasks
                .child(&second)
                .is_some_and(|child| child.phase.is_terminal())
        },
        "second child settles",
    )
    .await;

    // Resume moves the generation; the old guidance stays with generation 1 and a stale
    // generation cannot be targeted.
    fixture
        .tasks
        .resume_child("turn:parent", "session:parent", &first, "continue the job")
        .await
        .expect("resume accepted");
    fixture.runner.wait_started(&first, 2).await;
    let ctx2 = fixture.runner.contexts(&first)[1].clone();
    assert_eq!(ctx2.run_generation, 2, "a resume is a new generation");
    let stale = fixture
        .send(&first, "stale generation", Some(1), "op:stale")
        .expect_err("a stale generation is refused");
    assert!(
        stale.contains("generation") || stale.contains("run"),
        "the refusal names the generation: {stale}"
    );
    fixture
        .send(&first, "second guidance", Some(2), "op:g2")
        .expect("the current generation accepts guidance");

    let scope1 = ChildTurnScope {
        session_id: ctx1.child_session_id.clone(),
        branch_id: ctx1.child_branch_id.clone(),
        turn_id: "turn:child-1".to_string(),
    };
    let scope2 = ChildTurnScope {
        session_id: ctx2.child_session_id.clone(),
        branch_id: ctx2.child_branch_id.clone(),
        turn_id: "turn:child-2".to_string(),
    };
    let old = GuidanceSource::new(fixture.store.clone(), first.clone(), 1)
        .adopted_for_turn(&scope1)
        .expect("generation 1 guidance exists");
    assert!(old.text.contains("first guidance"), "{}", old.text);
    assert!(
        !old.text.contains("second guidance"),
        "a new generation's guidance must not leak into the old one: {}",
        old.text
    );
    let new = GuidanceSource::new(fixture.store.clone(), first.clone(), 2)
        .adopted_for_turn(&scope2)
        .expect("generation 2 guidance exists");
    assert!(new.text.contains("second guidance"), "{}", new.text);
    assert!(
        !new.text.contains("first guidance"),
        "old generation guidance must not reach the resumed run: {}",
        new.text
    );
    fixture.runner.finish(&first, committed("second done"));
    let _ = fixture.background;
    let _ = fixture.inputs;
    let _ = fixture.tasks;
    let _ = fixture.store;
    let _ = std::fs::remove_dir_all(&fixture.root);
}

// ---------------------------------------------------------------------------
// 3. child responses: rejection, parent-ended delivery, next-request delivery
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn task_respond_rejects_ended_or_stale_children_and_reaches_parent_next_request() {
    let fixture = ServiceFixture::new("respond-gen", 2);
    fixture.enable_resume_snapshot();
    let task_id = fixture.spawn("child job").await;
    fixture.runner.wait_started(&task_id, 1).await;
    let ctx1 = fixture.runner.contexts(&task_id)[0].clone();
    assert_eq!(ctx1.run_generation, 1);

    let reply = fixture
        .respond(
            &ctx1,
            "finding",
            "found an issue",
            "the header is stale",
            "op:r1",
        )
        .expect("a running child can respond");
    assert_eq!(reply.response_kind, "finding");
    assert_eq!(reply.run_generation, 1);
    let parent_branch =
        read_task_branch(&fixture.store, "session:parent", "branch:main").expect("parent branch");
    assert_eq!(parent_branch.responses.len(), 1);
    assert_eq!(parent_branch.responses[0].response_kind, "finding");
    assert_eq!(parent_branch.responses[0].source_kind, "integration");
    assert_eq!(parent_branch.responses[0].source, "subagent");

    fixture.runner.finish(&task_id, committed("child done"));
    wait_until(
        || {
            fixture
                .tasks
                .child(&task_id)
                .is_some_and(|child| child.phase.is_terminal())
        },
        "child settles",
    )
    .await;
    let ended = fixture
        .respond(&ctx1, "progress", "late", "after the end", "op:r-ended")
        .expect_err("an ended child cannot respond");
    assert!(
        ended.contains("settled") || ended.contains("running"),
        "the refusal names the phase: {ended}"
    );

    fixture
        .tasks
        .resume_child("turn:parent", "session:parent", &task_id, "continue")
        .await
        .expect("resume accepted");
    fixture.runner.wait_started(&task_id, 2).await;
    let ctx2 = fixture.runner.contexts(&task_id)[1].clone();
    assert_eq!(ctx2.run_generation, 2);
    let stale = fixture
        .respond(&ctx1, "progress", "stale", "old generation", "op:r-stale")
        .expect_err("a stale child generation cannot respond");
    assert!(
        stale.contains("generation") || stale.contains("run"),
        "the stale refusal names the generation: {stale}"
    );
    fixture
        .respond(&ctx2, "progress", "working", "on step 2", "op:r2")
        .expect("the current generation can respond");

    // The parent turn ends; the response is still durable on its branch and reaches the next
    // request rather than being lost.
    fixture
        .store
        .record_turn_terminal("turn:parent", "completed", "event:parent-terminal")
        .expect("parent turn terminal recorded");
    let reply = fixture
        .respond(
            &ctx2,
            "blocker",
            "later blocker",
            "the parent has ended",
            "op:r3",
        )
        .expect("a child can respond after the parent turn ended");
    assert_eq!(reply.response_kind, "blocker");
    let parent_branch =
        read_task_branch(&fixture.store, "session:parent", "branch:main").expect("parent branch");
    assert_eq!(
        parent_branch
            .responses
            .iter()
            .filter(|response| !response.accepted)
            .count(),
        3,
        "all three responses stay unaccepted until a parent request reads them"
    );
    let (text, refs) = fixture
        .pending("turn:next")
        .expect("the next request sees the unaccepted responses");
    for expected in ["the header is stale", "on step 2", "the parent has ended"] {
        assert!(text.contains(expected), "{expected} missing from {text}");
    }
    assert!(
        text.contains("not a final task result") || text.contains("not user"),
        "responses are distinguished from final results: {text}"
    );
    let message_refs: Vec<String> = refs
        .into_iter()
        .filter(|receipt| receipt.starts_with("reply:"))
        .collect();
    assert_eq!(message_refs.len(), 3, "one receipt per response");
    fixture.accept("turn:next", &message_refs);
    let parent_branch =
        read_task_branch(&fixture.store, "session:parent", "branch:main").expect("parent branch");
    assert!(
        parent_branch
            .responses
            .iter()
            .all(|response| response.accepted),
        "acceptance marks all delivered responses"
    );
    let remaining = fixture
        .pending("turn:next")
        .map(|(text, _)| text)
        .unwrap_or_default();
    assert!(
        !remaining.contains("not a final task result"),
        "accepted responses are not delivered twice: {remaining}"
    );
    fixture.runner.finish(&task_id, committed("resumed done"));
    let _ = fixture.background;
    let _ = fixture.inputs;
    let _ = fixture.tasks;
    let _ = fixture.store;
    let _ = std::fs::remove_dir_all(&fixture.root);
}

// ---------------------------------------------------------------------------
// 4. duplicates and acceptance idempotence
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn duplicate_send_respond_and_acceptance_are_idempotent() {
    let fixture = ServiceFixture::new("duplicates", 2);
    let task_id = fixture.spawn("child job").await;
    fixture.runner.wait_started(&task_id, 1).await;
    let ctx = fixture.runner.contexts(&task_id)[0].clone();

    let first_send = fixture
        .send(&task_id, "same guidance", None, "op:send-dup")
        .expect("first send");
    let second_send = fixture
        .send(&task_id, "same guidance", None, "op:send-dup")
        .expect("duplicate send");
    assert_eq!(first_send.message_id, second_send.message_id);
    assert_eq!(first_send.receipt, second_send.receipt);
    let child_state = read_task_branch(&fixture.store, &ctx.child_session_id, &ctx.child_branch_id)
        .expect("child branch");
    assert_eq!(
        child_state.guidance.len(),
        1,
        "duplicate send writes one record"
    );

    let source = GuidanceSource::new(fixture.store.clone(), task_id.clone(), 1);
    let child_scope = ChildTurnScope {
        session_id: ctx.child_session_id.clone(),
        branch_id: ctx.child_branch_id.clone(),
        turn_id: "turn:child".to_string(),
    };
    let adoption = source
        .adopted_for_turn(&child_scope)
        .expect("guidance offered");
    assert_eq!(adoption.refs.len(), 1);
    source.accepted(&child_scope, &adoption.refs);
    source.accepted(&child_scope, &adoption.refs);
    assert!(
        source.adopted_for_turn(&child_scope).is_none(),
        "accepted guidance is not offered again"
    );
    let accepted_guidance =
        branch_events(&fixture.store, &ctx.child_session_id, &ctx.child_branch_id)
            .iter()
            .filter(|(kind, _, _)| kind == "task_guidance_accepted")
            .count();
    assert_eq!(accepted_guidance, 1, "duplicate acceptance is one event");

    let first_reply = fixture
        .respond(&ctx, "progress", "step", "same response", "op:resp-dup")
        .expect("first respond");
    let second_reply = fixture
        .respond(&ctx, "progress", "step", "same response", "op:resp-dup")
        .expect("duplicate respond");
    assert_eq!(first_reply.response_id, second_reply.response_id);
    let first = fixture.pending("turn:parent").expect("response offered");
    let second = fixture
        .pending("turn:parent")
        .expect("response still offered");
    assert_eq!(first, second, "projection dedups duplicate records");
    assert_eq!(
        first.1.len(),
        1,
        "one receipt for one response: {:?}",
        first.1
    );
    fixture.accept("turn:parent", &first.1);
    fixture.accept("turn:parent", &first.1);
    assert!(fixture.pending("turn:parent").is_none());
    let accepted_responses = branch_events(&fixture.store, "session:parent", "branch:main")
        .iter()
        .filter(|(kind, _, _)| kind == "task_response_accepted")
        .count();
    assert_eq!(accepted_responses, 1, "duplicate acceptance is one event");
    fixture.runner.finish(&task_id, committed("done"));
    let _ = fixture.background;
    let _ = fixture.inputs;
    let _ = fixture.tasks;
    let _ = fixture.store;
    let _ = std::fs::remove_dir_all(&fixture.root);
}

// ---------------------------------------------------------------------------
// 5. crash recovery from the durable branch log
// ---------------------------------------------------------------------------

#[test]
fn durable_task_messages_survive_restart_and_are_accepted_once() {
    let root = temp_root("recovery");
    let child = Identity::new(
        "profile:task-msg",
        "instance:task-msg",
        1,
        "backend:local-harness",
        "session:parent--child",
        "branch:child",
    );
    let parent = Identity::new(
        "profile:task-msg",
        "instance:task-msg",
        1,
        "backend:local-harness",
        "session:parent",
        "branch:main",
    );
    {
        let store = open_store(&root, "recovery");
        let messages = TaskMessages::new(store.clone());
        let guidance = messages
            .guidance(&GuidanceRecord {
                sender: child.clone(),
                identity: child.clone(),
                task_id: "task:1".to_string(),
                run_generation: 1,
                message: "durable guidance".to_string(),
                parent_turn_id: "turn:parent".to_string(),
                operation_id: Some("op:guidance".to_string()),
            })
            .expect("guidance written");
        assert!(guidance.receipt.starts_with("guidance:"));
        let response = messages
            .response(&ResponseRecord {
                sender: parent.clone(),
                identity: parent.clone(),
                task_id: "task:1".to_string(),
                run_generation: 1,
                response_kind: "finding".to_string(),
                summary: "durable finding".to_string(),
                message: "a durable finding survives".to_string(),
                parent_turn_id: "turn:parent".to_string(),
                operation_id: Some("op:response".to_string()),
            })
            .expect("response written");
        assert!(response.receipt.starts_with("reply:"));
    }
    {
        let store = open_store(&root, "recovery");
        let child_state = read_task_branch(&store, &child.session_id, &child.branch_id)
            .expect("child branch after restart");
        assert_eq!(child_state.guidance.len(), 1);
        assert!(!child_state.guidance[0].accepted);
        let parent_state = read_task_branch(&store, &parent.session_id, &parent.branch_id)
            .expect("parent branch after restart");
        assert_eq!(parent_state.responses.len(), 1);
        assert!(!parent_state.responses[0].accepted);

        let source = GuidanceSource::new(store.clone(), "task:1".to_string(), 1);
        let child_scope = ChildTurnScope {
            session_id: child.session_id.clone(),
            branch_id: child.branch_id.clone(),
            turn_id: "turn:child".to_string(),
        };
        let adoption = source
            .adopted_for_turn(&child_scope)
            .expect("guidance recovered after restart");
        assert!(
            adoption.text.contains("durable guidance"),
            "{}",
            adoption.text
        );
        source.accepted(&child_scope, &adoption.refs);
        let messages = TaskMessages::new(store.clone());
        messages
            .accept_response(&parent, "task:1", 1, &parent_state.responses[0].response_id)
            .expect("response accepted");
    }
    {
        let store = open_store(&root, "recovery");
        let source = GuidanceSource::new(store.clone(), "task:1".to_string(), 1);
        let child_scope = ChildTurnScope {
            session_id: child.session_id.clone(),
            branch_id: child.branch_id.clone(),
            turn_id: "turn:child".to_string(),
        };
        assert!(
            source.adopted_for_turn(&child_scope).is_none(),
            "accepted guidance stays accepted after another restart"
        );
        let parent_state = read_task_branch(&store, &parent.session_id, &parent.branch_id)
            .expect("parent branch after second restart");
        assert!(parent_state.responses[0].accepted);
        let accepted = branch_events(&store, &parent.session_id, &parent.branch_id)
            .iter()
            .filter(|(kind, _, _)| kind == "task_response_accepted")
            .count();
        assert_eq!(accepted, 1);
    }
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_failed_request_does_not_accept_task_message_receipts() {
    let root = temp_root("failed-request");
    let workspace = root.join("workspace");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::failing("the network was down"),
    ])));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.profile_id = "profile:task-msg".to_string();
    let harness = Harness::open(config)
        .expect("harness opens")
        .with_provider(provider);
    let identity = harness.instance_identity().with_turn("turn:failed");
    let messages = TaskMessages::new(harness.store().clone());
    messages
        .response(&ResponseRecord {
            sender: identity.clone(),
            identity: identity.clone(),
            task_id: "task:1".to_string(),
            run_generation: 1,
            response_kind: "finding".to_string(),
            summary: "unread finding".to_string(),
            message: "must stay unaccepted".to_string(),
            parent_turn_id: "turn:failed".to_string(),
            operation_id: Some("op:failed-response".to_string()),
        })
        .expect("response written");
    messages
        .guidance(&GuidanceRecord {
            sender: identity.clone(),
            identity: identity.clone(),
            task_id: "task:1".to_string(),
            run_generation: 1,
            message: "must stay unaccepted".to_string(),
            parent_turn_id: "turn:failed".to_string(),
            operation_id: Some("op:failed-guidance".to_string()),
        })
        .expect("guidance written");
    let _ = harness
        .run_once(
            identity.clone(),
            "submission:failed",
            &json!({"text": "go"}),
            TurnControl::headless(CancelToken::new()),
        )
        .await;
    let state = read_task_branch(harness.store(), &identity.session_id, &identity.branch_id)
        .expect("branch state");
    assert!(
        state.responses.iter().all(|response| !response.accepted),
        "a request that produced no answer must not accept the response"
    );
    assert!(
        state.guidance.iter().all(|guidance| !guidance.accepted),
        "a request that produced no answer must not accept the guidance"
    );
    let accepted = branch_events(harness.store(), &identity.session_id, &identity.branch_id)
        .iter()
        .filter(|(kind, _, _)| kind == "task_response_accepted" || kind == "task_guidance_accepted")
        .count();
    assert_eq!(accepted, 0);
    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 6. fork cuts and branch-local acceptance
// ---------------------------------------------------------------------------

#[test]
fn fork_cut_and_acceptance_stay_on_their_own_branch() {
    let root = temp_root("fork");
    let store = open_store(&root, "fork");
    let main = Identity::new(
        "profile:task-msg",
        "instance:task-msg",
        1,
        "backend:local-harness",
        "session:fork",
        "branch:main",
    )
    .with_turn("turn:t1");
    let seed = |label: &str, text: &str| {
        let blob = store.put_blob(text.as_bytes()).expect("blob");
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
        let turn_id = format!("turn:{label}");
        let identity = main.clone().with_turn(&turn_id);
        let written = store
            .append_events(vec![NewEvent::new(
                format!("event:{label}-user"),
                Category::UserIntent,
                &identity,
                payload,
            )])
            .expect("seed");
        let last = written
            .iter()
            .map(|event| event.sequence)
            .max()
            .unwrap_or(0);
        store
            .publish_through("session:fork", "branch:main", last)
            .expect("publish");
        written[0].clone()
    };
    seed("t1", "first");
    let messages = TaskMessages::new(store.clone());
    messages
        .guidance(&GuidanceRecord {
            sender: main.clone(),
            identity: main.clone(),
            task_id: "task:1".to_string(),
            run_generation: 1,
            message: "pre-cut guidance".to_string(),
            parent_turn_id: "turn:t1".to_string(),
            operation_id: Some("op:g1".to_string()),
        })
        .expect("pre-cut guidance");
    messages
        .response(&ResponseRecord {
            sender: main.clone(),
            identity: main.clone(),
            task_id: "task:1".to_string(),
            run_generation: 1,
            response_kind: "finding".to_string(),
            summary: "pre-cut finding".to_string(),
            message: "a pre-cut finding".to_string(),
            parent_turn_id: "turn:t1".to_string(),
            operation_id: Some("op:r1".to_string()),
        })
        .expect("pre-cut response");
    let anchor = seed("t2", "second");
    store
        .record_branch_fork(BranchForkRequest::recall(
            &main.clone().with_turn("turn:t2"),
            "event:fork-record",
            "branch:forked",
            "turn:t2",
            &anchor.event_id,
        ))
        .expect("fork recorded");

    // Post-cut messages stay on main.
    messages
        .guidance(&GuidanceRecord {
            sender: main.clone(),
            identity: main.clone(),
            task_id: "task:1".to_string(),
            run_generation: 1,
            message: "post-cut guidance".to_string(),
            parent_turn_id: "turn:t2".to_string(),
            operation_id: Some("op:g2".to_string()),
        })
        .expect("post-cut guidance");
    messages
        .response(&ResponseRecord {
            sender: main.clone(),
            identity: main.clone(),
            task_id: "task:1".to_string(),
            run_generation: 1,
            response_kind: "blocker".to_string(),
            summary: "post-cut blocker".to_string(),
            message: "a post-cut blocker".to_string(),
            parent_turn_id: "turn:t2".to_string(),
            operation_id: Some("op:r2".to_string()),
        })
        .expect("post-cut response");

    let forked = read_task_branch(&store, "session:fork", "branch:forked").expect("forked branch");
    assert_eq!(forked.guidance.len(), 1, "post-cut guidance does not leak");
    assert_eq!(forked.responses.len(), 1, "post-cut response does not leak");
    let main_state = read_task_branch(&store, "session:fork", "branch:main").expect("main branch");
    assert_eq!(main_state.guidance.len(), 2);
    assert_eq!(main_state.responses.len(), 2);

    let mut forked_identity = main.clone();
    forked_identity.branch_id = "branch:forked".to_string();
    messages
        .accept_guidance(
            &forked_identity,
            "task:1",
            1,
            &forked.guidance[0].message_id,
        )
        .expect("accept guidance on fork");
    messages
        .accept_response(
            &forked_identity,
            "task:1",
            1,
            &forked.responses[0].response_id,
        )
        .expect("accept response on fork");
    let forked = read_task_branch(&store, "session:fork", "branch:forked").expect("forked branch");
    assert!(forked.guidance[0].accepted && forked.responses[0].accepted);
    let main_state = read_task_branch(&store, "session:fork", "branch:main").expect("main branch");
    assert!(
        !main_state.guidance[0].accepted && !main_state.responses[0].accepted,
        "acceptance on the forked branch does not consume the main branch's receipt"
    );
    let _ = store;
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 7. wait wake rules and source kinds
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn closing_progress_wait_wakes_for_activity_without_claiming_completion() {
    let fixture = ServiceFixture::new("closing-progress", 1);
    let task_id = fixture.spawn("child job").await;
    fixture.runner.wait_started(&task_id, 1).await;
    let ctx = fixture.runner.contexts(&task_id)[0].clone();
    let waiting = tokio::spawn({
        let inputs = Arc::clone(&fixture.inputs);
        let identity = fixture.identity.clone();
        async move {
            inputs
                .wait(
                    &identity,
                    AsyncWaitSelector::Progress,
                    Duration::from_secs(5),
                    CancelToken::new(),
                )
                .await
        }
    });
    tokio::time::sleep(Duration::from_millis(25)).await;
    fixture
        .respond(
            &ctx,
            "progress",
            "still working",
            "another durable step",
            "op:progress-close",
        )
        .expect("progress response");
    assert_eq!(
        waiting.await.expect("progress wait joins"),
        AsyncWaitReadiness::Progress
    );
    let (text, _) = fixture
        .pending("turn:parent")
        .expect("progress remains a projection");
    assert!(text.contains("still working"), "{text}");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn wait_wakes_on_blocker_and_finding_but_not_progress_or_cancel() {
    let fixture = ServiceFixture::new("wait-wake", 2);
    let task_id = fixture.spawn("child job").await;
    fixture.runner.wait_started(&task_id, 1).await;
    let ctx = fixture.runner.contexts(&task_id)[0].clone();

    // Progress does not wake wait; it is still delivered on the next request.
    let waiting = {
        let tool = WaitTool::new(fixture.inputs.async_inputs());
        let ctx = fixture.tool_context();
        let arguments = json!({"timeoutMs": 150});
        tokio::spawn(async move {
            let prepared = tool.prepare(&arguments, &ctx).expect("prepare");
            tool.execute(&prepared, ctx, CancelToken::new()).await
        })
    };
    tokio::time::sleep(Duration::from_millis(25)).await;
    fixture
        .respond(&ctx, "progress", "working", "step one", "op:progress")
        .expect("progress response");
    let execution = waiting.await.expect("wait ends");
    assert_eq!(
        execution.details.expect("details")["reason"],
        json!("timeout"),
        "progress must not manufacture a wait wake: {}",
        execution.summary
    );
    let (text, refs) = fixture
        .pending("turn:parent")
        .expect("progress still pending");
    assert!(text.contains("step one"), "{text}");
    fixture.accept("turn:parent", &refs);
    assert!(fixture.pending("turn:parent").is_none());

    // A blocker wakes wait without consuming the receipt.
    let waiting = {
        let tool = WaitTool::new(fixture.inputs.async_inputs());
        let ctx = fixture.tool_context();
        let arguments = json!({"taskId": task_id, "timeoutMs": 10_000});
        tokio::spawn(async move {
            let prepared = tool.prepare(&arguments, &ctx).expect("prepare");
            tool.execute(&prepared, ctx, CancelToken::new()).await
        })
    };
    tokio::time::sleep(Duration::from_millis(25)).await;
    fixture
        .respond(
            &ctx,
            "blocker",
            "need the schema",
            "the schema is missing",
            "op:blocker",
        )
        .expect("blocker response");
    let execution = tokio::time::timeout(Duration::from_secs(5), waiting)
        .await
        .expect("wait wakes promptly")
        .expect("wait task joins");
    let details = execution.details.clone().expect("details");
    assert_eq!(details["reason"], json!("result"));
    assert_eq!(details["kind"], json!("message"));
    assert_eq!(details["status"], json!("blocker"));
    assert_eq!(details["taskId"], json!(task_id));
    assert_eq!(
        execution.details.expect("details")["kind"],
        json!("message")
    );
    let (text, refs) = fixture
        .pending("turn:parent")
        .expect("blocker response is still pending after wait");
    assert!(text.contains("the schema is missing"), "{text}");
    fixture.accept("turn:parent", &refs);

    // A finding wakes wait as well.
    let waiting = {
        let tool = WaitTool::new(fixture.inputs.async_inputs());
        let ctx = fixture.tool_context();
        let arguments = json!({"timeoutMs": 10_000});
        tokio::spawn(async move {
            let prepared = tool.prepare(&arguments, &ctx).expect("prepare");
            tool.execute(&prepared, ctx, CancelToken::new()).await
        })
    };
    tokio::time::sleep(Duration::from_millis(25)).await;
    fixture
        .respond(
            &ctx,
            "finding",
            "found it",
            "the header explains it",
            "op:finding",
        )
        .expect("finding response");
    let execution = tokio::time::timeout(Duration::from_secs(5), waiting)
        .await
        .expect("wait wakes promptly")
        .expect("wait task joins");
    let details = execution.details.clone().expect("details");
    assert_eq!(details["reason"], json!("result"));
    assert_eq!(details["status"], json!("finding"));
    let (_, refs) = fixture
        .pending("turn:parent")
        .expect("finding response is pending after the wait");
    fixture.accept("turn:parent", &refs);
    assert!(fixture.pending("turn:parent").is_none());

    // Cancellation ends wait as interrupted, never as a completion.
    let cancel = CancelToken::new();
    let cancel_for_task = cancel.clone();
    let waiting = {
        let tool = WaitTool::new(fixture.inputs.async_inputs());
        let ctx = fixture.tool_context();
        let arguments = json!({"timeoutMs": 10_000});
        tokio::spawn(async move {
            let prepared = tool.prepare(&arguments, &ctx).expect("prepare");
            tool.execute(&prepared, ctx, cancel_for_task).await
        })
    };
    tokio::time::sleep(Duration::from_millis(25)).await;
    cancel.cancel("test stop", "2026-12-20T00:00:00.000Z");
    let execution = waiting.await.expect("wait returns on cancel");
    assert_eq!(
        execution.details.expect("details")["reason"],
        json!("interrupted"),
        "a cancelled wait is not a result: {}",
        execution.summary
    );
    fixture.runner.finish(&task_id, committed("done"));
    let _ = fixture.background;
    let _ = fixture.inputs;
    let _ = fixture.tasks;
    let _ = fixture.store;
    let _ = std::fs::remove_dir_all(&fixture.root);
}

// ---------------------------------------------------------------------------
// 8. fish off/on, foreign scope refusal, recursive scheduling
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn fish_on_and_off_plain_spawns_carry_messages_and_reject_foreign_scope() {
    for (label, fish_on) in [("fish-off", false), ("fish-on", true)] {
        let fixture = ServiceFixture::new(label, 2);
        if fish_on {
            fixture
                .store
                .config_patch(ConfigPatchRequest {
                    namespace: pet_harness::config_service::CONNECTIONS_NAMESPACE.to_string(),
                    expected_revision: None,
                    document: json!({"fishSchool": {"enabled": true}}),
                    fingerprint: json!({"fishSchool": {"enabled": true}}),
                    mutation_id: format!("mutation:{label}"),
                    activation: Activation::Applied,
                })
                .expect("fish school switch");
            assert!(fixture.tasks.fish_school_enabled());
        }
        let task_id = fixture.spawn("plain job").await;
        fixture.runner.wait_started(&task_id, 1).await;
        let ctx = fixture.runner.contexts(&task_id)[0].clone();

        // A foreign session/branch cannot send guidance to this child.
        let mut foreign_session =
            fixture.send_call(&task_id, "wrong session", None, "op:foreign-session");
        foreign_session.identity.session_id = "session:other".to_string();
        let err = fixture
            .tasks
            .send_guidance(&foreign_session)
            .expect_err("another session cannot send");
        assert!(
            err.contains("not your child") || err.contains("session") || err.contains("belong"),
            "the refusal names the ownership mismatch: {err}"
        );
        let mut foreign_branch =
            fixture.send_call(&task_id, "wrong branch", None, "op:foreign-branch");
        foreign_branch.identity.branch_id = "branch:other".to_string();
        let err = fixture
            .tasks
            .send_guidance(&foreign_branch)
            .expect_err("another branch cannot send");
        assert!(
            err.contains("branch") || err.contains("route") || err.contains("turn"),
            "the refusal names the branch mismatch: {err}"
        );
        assert!(
            read_task_branch(&fixture.store, &ctx.child_session_id, &ctx.child_branch_id)
                .expect("child branch")
                .guidance
                .is_empty(),
            "refused sends write nothing"
        );
        fixture
            .send(&task_id, "valid guidance", None, "op:valid")
            .expect("the owning parent can send");
        fixture
            .respond(
                &ctx,
                "finding",
                "child finding",
                "the child found something",
                "op:valid-r",
            )
            .expect("the child can respond");
        let child_state =
            read_task_branch(&fixture.store, &ctx.child_session_id, &ctx.child_branch_id)
                .expect("child branch");
        assert_eq!(child_state.guidance.len(), 1);
        assert_eq!(
            branch_events(&fixture.store, "session:parent", "branch:main")
                .iter()
                .filter(|(kind, _, _)| kind == "task_response")
                .count(),
            1
        );
        // The child task table (the factory) still has no task.* scheduling tool: only the
        // runner-injected task.respond exists, which the real request test checks above.
        fixture.runner.finish(&task_id, committed("done"));
        let _ = fixture.background;
        let _ = fixture.inputs;
        let _ = fixture.tasks;
        let _ = fixture.store;
        let _ = std::fs::remove_dir_all(&fixture.root);
    }
}

// ---------------------------------------------------------------------------
// 9. a blocker/finding survives the task's cancellation for both wait selectors
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn wait_id_and_any_return_an_unaccepted_blocker_after_the_task_is_cancelled() {
    let fixture = ServiceFixture::new("wait-cancel-blocker", 2);

    // wait(id): the blocker is written first, then the task is cancelled.
    let id_task = fixture.spawn("child that blocks then gets stopped").await;
    fixture.runner.wait_started(&id_task, 1).await;
    let ctx = fixture.runner.contexts(&id_task)[0].clone();
    fixture
        .respond(
            &ctx,
            "blocker",
            "schema missing",
            "the schema file is required",
            "op:blocker-id",
        )
        .expect("blocker response");
    assert!(fixture.tasks.cancel(&id_task), "cancel is accepted");
    wait_until(
        || {
            fixture
                .tasks
                .child(&id_task)
                .is_some_and(|child| child.phase.is_terminal())
        },
        "the cancelled child settles",
    )
    .await;

    let readiness = fixture
        .inputs
        .wait(
            &fixture.identity,
            AsyncWaitSelector::Id(id_task.clone()),
            Duration::from_secs(5),
            CancelToken::new(),
        )
        .await;
    let item = match readiness {
        AsyncWaitReadiness::Item(item) => item,
        other => panic!("wait(id) must report the blocker, not {other:?}"),
    };
    assert_eq!(item.kind, AsyncInputKind::Message, "{item:?}");
    assert_eq!(item.status, "blocker", "{item:?}");
    assert_eq!(item.task_id, id_task, "{item:?}");
    let receipt = item
        .receipt
        .clone()
        .expect("the blocker is still unaccepted");
    fixture.accept("turn:parent", &[receipt]);

    // Cancellation itself never manufactures a completion: with the blocker accepted there is
    // nothing to report, so the same wait ends on its deadline.
    let readiness = fixture
        .inputs
        .wait(
            &fixture.identity,
            AsyncWaitSelector::Id(id_task.clone()),
            Duration::from_millis(150),
            CancelToken::new(),
        )
        .await;
    assert_eq!(
        readiness,
        AsyncWaitReadiness::Timeout,
        "a cancelled task must not wake wait as a completion"
    );

    // wait(any): the same ordering through the other selector.
    let any_task = fixture
        .spawn("second child that blocks then gets stopped")
        .await;
    fixture.runner.wait_started(&any_task, 1).await;
    let ctx = fixture.runner.contexts(&any_task)[0].clone();
    fixture
        .respond(
            &ctx,
            "finding",
            "found it",
            "the header explains it",
            "op:finding-any",
        )
        .expect("finding response");
    assert!(fixture.tasks.cancel(&any_task), "cancel is accepted");
    wait_until(
        || {
            fixture
                .tasks
                .child(&any_task)
                .is_some_and(|child| child.phase.is_terminal())
        },
        "the second cancelled child settles",
    )
    .await;

    let readiness = fixture
        .inputs
        .wait(
            &fixture.identity,
            AsyncWaitSelector::Any,
            Duration::from_secs(5),
            CancelToken::new(),
        )
        .await;
    let item = match readiness {
        AsyncWaitReadiness::Item(item) => item,
        other => panic!("wait(any) must report the finding, not {other:?}"),
    };
    assert_eq!(item.kind, AsyncInputKind::Message, "{item:?}");
    assert_eq!(item.status, "finding", "{item:?}");
    assert_eq!(item.task_id, any_task, "{item:?}");

    fixture.runner.finish(&any_task, committed("done"));
    let _ = fixture.background;
    let _ = fixture.inputs;
    let _ = fixture.tasks;
    let _ = fixture.store;
    let _ = std::fs::remove_dir_all(&fixture.root);
}

// ---------------------------------------------------------------------------
// 10. queued child settlement retry, settlement/message race, reviewer origin
// ---------------------------------------------------------------------------

fn refuse_task_state_updates(root: &Path, task_id: &str) -> rusqlite::Connection {
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
        .expect("raw connection");
    raw.execute_batch(&format!(
        "CREATE TRIGGER refuse_task_state_{} BEFORE UPDATE OF state ON task_children \
         WHEN NEW.task_id = '{task_id}' \
         BEGIN SELECT RAISE(ABORT, 'settle refused for this test'); END;",
        task_id.replace([':', '-'], "_")
    ))
    .expect("trigger installed");
    raw
}

fn drop_trigger(raw: &rusqlite::Connection, task_id: &str) {
    raw.execute_batch(&format!(
        "DROP TRIGGER refuse_task_state_{}",
        task_id.replace([':', '-'], "_")
    ))
    .expect("trigger removed");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_queued_child_refused_once_settles_by_itself_refunds_and_advances_the_queue() {
    let fixture = ServiceFixture::new("queued-retry", 1);
    let first = fixture.spawn("first job").await;
    fixture.runner.wait_started(&first, 1).await;
    let queued = fixture
        .spawn("queued job that cannot be admitted yet")
        .await;
    let next = fixture
        .spawn("third job waiting behind the failed admission")
        .await;

    let raw = refuse_task_state_updates(&fixture.root, &queued);
    fixture.runner.finish(&first, committed("first done"));
    wait_until(
        || fixture.tasks.settlement_failure(&queued).is_some(),
        "the queued child's settlement is refused once",
    )
    .await;
    assert_eq!(
        fixture.tasks.child(&queued).map(|child| child.phase),
        Some(pet_harness::tasks::ChildPhase::Queued),
        "a refused settlement must not publish a terminal phase"
    );
    // No service API is called after this point: the rejected settlement must retry itself,
    // refund its reservation and let the queue behind it advance.
    drop_trigger(&raw, &queued);
    drop(raw);

    wait_until(
        || {
            fixture
                .tasks
                .child(&queued)
                .is_some_and(|child| child.phase.is_terminal())
                && fixture.tasks.read(&queued).is_some()
        },
        "the queued child settles on its own after the refusal clears",
    )
    .await;
    assert!(
        fixture.tasks.settlement_failure(&queued).is_none(),
        "the retried settlement is no longer pending"
    );
    assert_eq!(
        fixture
            .tasks
            .ledger("turn:parent")
            .expect("ledger")
            .child_reserved(&queued),
        0,
        "the reservation comes back with the settlement"
    );
    fixture.runner.wait_started(&next, 1).await;
    assert_eq!(
        fixture.runner.contexts(&next).len(),
        1,
        "the queue advanced to the child behind the one that failed admission"
    );
    let _ = fixture.background;
    let _ = fixture.inputs;
    let _ = fixture.tasks;
    let _ = fixture.store;
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_cancelled_queued_child_retries_its_settlement_without_any_new_call() {
    let fixture = ServiceFixture::new("queued-cancel-retry", 1);
    let running = fixture.spawn("first job holds the only slot").await;
    fixture.runner.wait_started(&running, 1).await;
    let queued = fixture.spawn("queued job that will be cancelled").await;

    let raw = refuse_task_state_updates(&fixture.root, &queued);
    assert!(
        fixture.tasks.cancel(&queued),
        "cancel of a queued child is accepted"
    );
    wait_until(
        || fixture.tasks.settlement_failure(&queued).is_some(),
        "the queued cancellation's settlement is refused once",
    )
    .await;
    assert_eq!(
        fixture.tasks.child(&queued).map(|child| child.phase),
        Some(pet_harness::tasks::ChildPhase::Queued),
        "the refused settlement leaves the queued phase in place"
    );

    drop_trigger(&raw, &queued);
    drop(raw);
    wait_until(
        || {
            fixture
                .tasks
                .child(&queued)
                .is_some_and(|child| child.phase.is_terminal())
        },
        "the cancelled queued child settles on its own",
    )
    .await;
    let result = fixture.tasks.read(&queued).expect("the settled result");
    assert_eq!(result.kind, pet_harness::tasks::ResultKind::Cancelled);
    assert!(
        result.summary.contains("had not started"),
        "the retried record is the frozen not-started cancellation: {}",
        result.summary
    );
    assert!(
        fixture.tasks.settlement_failure(&queued).is_none(),
        "the pending settlement is gone after the automatic retry"
    );
    let _ = fixture.background;
    let _ = fixture.inputs;
    let _ = fixture.tasks;
    let _ = fixture.store;
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn messages_are_refused_in_both_directions_once_settlement_is_decided() {
    let fixture = ServiceFixture::new("settling-messages", 2);
    let task_id = fixture.spawn("child that is about to end").await;
    fixture.runner.wait_started(&task_id, 1).await;
    let ctx = fixture.runner.contexts(&task_id)[0].clone();

    fixture
        .send(&task_id, "early guidance", None, "op:early")
        .expect("guidance accepted while the run was still live");

    let raw = refuse_task_state_updates(&fixture.root, &task_id);
    fixture.runner.finish(&task_id, committed("done"));
    wait_until(
        || fixture.tasks.settlement_failure(&task_id).is_some(),
        "the child's settlement was decided and its write refused",
    )
    .await;

    let send_err = fixture
        .send(&task_id, "too late guidance", None, "op:settling")
        .expect_err("a child whose settlement is already decided cannot receive guidance");
    assert!(
        send_err.contains("ending") || send_err.contains("settle") || send_err.contains("running"),
        "the refusal names the closing generation: {send_err}"
    );
    let respond_err = fixture
        .respond(
            &ctx,
            "progress",
            "after decision",
            "the child cannot respond after its end was decided",
            "op:settling-r",
        )
        .expect_err("a child whose settlement is already decided cannot respond");
    assert!(
        respond_err.contains("ending")
            || respond_err.contains("settle")
            || respond_err.contains("running"),
        "the refusal names the closing generation: {respond_err}"
    );
    let child_state = read_task_branch(&fixture.store, &ctx.child_session_id, &ctx.child_branch_id)
        .expect("child branch");
    assert_eq!(
        child_state.guidance.len(),
        1,
        "a refused send writes nothing"
    );
    let parent_state =
        read_task_branch(&fixture.store, "session:parent", "branch:main").expect("parent branch");
    assert!(
        parent_state.responses.is_empty(),
        "a refused respond writes nothing"
    );

    drop_trigger(&raw, &task_id);
    drop(raw);
    wait_until(
        || {
            fixture
                .tasks
                .child(&task_id)
                .is_some_and(|child| child.phase.is_terminal())
        },
        "the settlement retries and becomes terminal",
    )
    .await;
    let _ = fixture.background;
    let _ = fixture.inputs;
    let _ = fixture.tasks;
    let _ = fixture.store;
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_cancelled_auto_reviewer_without_an_accepted_row_never_reenters_the_next_turn() {
    use pet_harness::tasks::TaskOrigin;

    let fixture = ServiceFixture::new("reviewer-origin", 2);
    let auto_reviewer = fixture
        .spawn_with_origin("automatic review", TaskOrigin::AutoReviewer, None)
        .await;
    fixture.runner.wait_started(&auto_reviewer, 1).await;
    assert!(
        fixture.tasks.cancel(&auto_reviewer),
        "reviewer cancel accepted"
    );
    wait_until(
        || {
            fixture
                .tasks
                .child(&auto_reviewer)
                .is_some_and(|child| child.phase.is_terminal())
        },
        "the cancelled reviewer settles",
    )
    .await;

    let ordinary = fixture
        .spawn_with_origin("model-spawned reviewer", TaskOrigin::ModelTaskSpawn, None)
        .await;
    fixture.runner.wait_started(&ordinary, 1).await;
    fixture
        .runner
        .finish(&ordinary, committed("model reviewer result"));
    wait_until(
        || {
            fixture
                .tasks
                .child(&ordinary)
                .is_some_and(|child| child.phase.is_terminal())
        },
        "the model-spawned reviewer settles",
    )
    .await;

    let unaccepted_scope = fixture
        .store
        .task_results_unaccepted_in_scope(&fixture.identity.session_id, &fixture.identity.branch_id)
        .expect("unaccepted scope rows");
    let ids: Vec<&str> = unaccepted_scope
        .iter()
        .map(|row| row.task_id.as_str())
        .collect();
    assert!(
        !ids.contains(&auto_reviewer.as_str()),
        "an unconsumed automatic reviewer is not an unread subtask result: {ids:?}"
    );
    assert!(
        ids.contains(&ordinary.as_str()),
        "a model-spawned reviewer stays an ordinary unread subtask result: {ids:?}"
    );
    let unaccepted_turn = fixture
        .store
        .task_results_unaccepted("turn:parent")
        .expect("unaccepted turn rows");
    assert!(
        !unaccepted_turn
            .iter()
            .any(|row| row.task_id == auto_reviewer),
        "the turn-scoped unaccepted read excludes the automatic reviewer too"
    );
    let (text, _refs) = fixture
        .pending("turn:next")
        .expect("the model-spawned reviewer is offered to the next turn");
    assert!(
        !text.contains(&auto_reviewer),
        "the automatic reviewer must not enter the next turn: {text}"
    );
    assert!(
        text.contains(&ordinary),
        "the ordinary model-spawned child result still travels: {text}"
    );

    let _ = fixture.background;
    let _ = fixture.inputs;
    let _ = fixture.tasks;
    let _ = fixture.store;
    let _ = std::fs::remove_dir_all(&fixture.root);
}

fn turn_request(store: &Store, identity: &Identity, submission: &str, text: &str) -> TurnRequest {
    let payload = json!({"text": text});
    let dedup = DedupKey::from_identity(identity, submission);
    let receipt = match store
        .accept_submission(
            &dedup,
            &payload,
            &format!("receipt:{}", submission.replace(':', "-")),
            None,
        )
        .expect("submission accepted")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("submission conflict"),
    };
    TurnRequest {
        identity: identity.clone(),
        submission_id: submission.to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: text.to_string(),
        verification: None,
        attachments: Vec::new(),
    }
}

fn scripted_runner(fixture: &ServiceFixture, provider: Arc<ScriptedProvider>) -> TurnRunner {
    let mut config = LoopConfig {
        provider_id: provider.provider_id().to_string(),
        model_id: provider.default_model_id().to_string(),
        interactive: false,
        ui_available: false,
        mode: PermissionMode::Yolo,
        max_output_tokens: Some(256),
        system_prompt: format!("Workspace root: {}", fixture.workspace.display()),
        ..LoopConfig::default()
    };
    config.budget.max_model_requests = Some(20);
    config.budget.max_wall_clock_ms = 60_000;
    config.wall_clock_explicit = true;
    TurnRunner::new(
        fixture.store.clone(),
        provider,
        pet_tools::registry(&fixture.workspace),
        PolicyConfig::for_workspace(&fixture.workspace.display().to_string(), 1),
        Arc::new(ProcessVerifier::new()),
        config,
    )
    .with_child_results(fixture.inputs.child_results())
    .with_async_inputs(fixture.inputs.async_inputs())
}

async fn settled_child(fixture: &ServiceFixture, summary: &str) -> String {
    let task_id = fixture.spawn("child job for mixed inputs").await;
    fixture.runner.wait_started(&task_id, 1).await;
    fixture.runner.finish(&task_id, committed(summary));
    wait_until(
        || {
            fixture
                .tasks
                .child(&task_id)
                .is_some_and(|child| child.phase.is_terminal())
        },
        "the mixed-input child settles",
    )
    .await;
    task_id
}

fn write_exec_terminal(store: &Store, identity: &Identity, task_id: &str, cwd: &Path) -> String {
    let journal = pet_harness::background_journal::StoreBackgroundJournal::new(store.clone());
    let start = journal
        .started(&ExecStartRecord {
            identity: identity.clone(),
            task_id: task_id.to_string(),
            program: "worker".to_string(),
            args: Vec::new(),
            cwd: cwd.display().to_string(),
        })
        .expect("exec start written");
    journal
        .ended(&ExecEndedRecord {
            identity: identity.clone(),
            task_id: task_id.to_string(),
            revision: start.revision,
            program: "worker".to_string(),
            status: "completed",
            exit_code: Some(0),
            stop_reason: None,
            stdout_ref: None,
            stderr_ref: None,
        })
        .expect("exec end written");
    format!("exec:{task_id}@{}", start.revision)
}

fn write_response(
    store: &Store,
    identity: &Identity,
    task_id: &str,
    operation: &str,
    summary: &str,
    message: &str,
) -> pet_harness::task_messages::ResponseFact {
    TaskMessages::new(store.clone())
        .response(&ResponseRecord {
            sender: identity.clone(),
            identity: identity.clone(),
            task_id: task_id.to_string(),
            run_generation: 1,
            response_kind: "finding".to_string(),
            summary: summary.to_string(),
            message: message.to_string(),
            parent_turn_id: identity.turn_id.clone().unwrap_or_default(),
            operation_id: Some(operation.to_string()),
        })
        .expect("response written")
}

fn joined_request(request: &ProviderRequest) -> String {
    request
        .messages
        .iter()
        .map(|message| message.text.as_str())
        .collect::<Vec<_>>()
        .join("\n")
}

fn reopened_inputs(root: &Path, store: &Store) -> Arc<AsyncInputs> {
    let tasks = TaskService::new(
        TaskConfig::new(2),
        Arc::new(ControlledRunner::default()) as Arc<dyn ChildRunner>,
        root.join("tasks"),
    )
    .with_store(store.clone());
    let background = Arc::new(BackgroundProcesses::new());
    background.set_output_blob(Arc::new(StoreOutputBlob(store.clone())));
    background.set_journal(Arc::new(
        pet_harness::background_journal::StoreBackgroundJournal::new(store.clone()),
    ));
    Arc::new(AsyncInputs::new(store.clone(), tasks, background))
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn mixed_child_exec_reply_survives_a_partial_ack_failure_and_replays_nothing() {
    let fixture = ServiceFixture::new("mixed-partial-ack", 2);
    let child_task = settled_child(&fixture, "MIXED-CHILD-RESULT").await;
    let exec_receipt = write_exec_terminal(
        &fixture.store,
        &fixture.identity,
        "bg-mixed",
        &fixture.workspace,
    );
    let reply = write_response(
        &fixture.store,
        &fixture.identity,
        &child_task,
        "op:mixed-reply",
        "MIXED-REPLY-SUMMARY",
        "MIXED-REPLY-MESSAGE",
    );
    let (before_text, refs) = fixture
        .pending("turn:parent")
        .expect("the mixed inputs are projected");
    assert!(before_text.contains("MIXED-CHILD-RESULT"), "{before_text}");
    assert!(before_text.contains("MIXED-REPLY-MESSAGE"), "{before_text}");
    assert!(before_text.contains("bg-mixed"), "{before_text}");
    assert_eq!(refs.len(), 3, "child, exec and reply receipts: {refs:?}");
    assert!(refs.iter().any(|receipt| receipt == &exec_receipt));
    assert!(refs.iter().any(|receipt| receipt == &reply.receipt));

    // The second acceptance class (exec) fails its legacy write while the reply's batch
    // consumption facts already committed.
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(fixture.store.root()))
        .expect("raw connection");
    raw.execute_batch(
        "CREATE TRIGGER refuse_mixed_exec_accepted BEFORE INSERT ON events \
         WHEN json_extract(NEW.envelope, '$.payload.kind') = 'background_accepted' \
         BEGIN SELECT RAISE(ABORT, 'exec ack refused for this test'); END;",
    )
    .expect("exec ACK refusal trigger");

    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("first request received"),
        ScriptedTurn::text("second request received"),
    ])));
    let runner = scripted_runner(&fixture, Arc::clone(&provider));
    let first = runner
        .run_turn(
            turn_request(
                &fixture.store,
                &fixture.identity,
                "submission:mixed-1",
                "read the mixed inputs",
            ),
            TurnControl::headless(CancelToken::new()),
        )
        .await
        .expect("the first turn succeeds");
    assert_eq!(first.answer, "first request received");
    let requests = provider.requests();
    assert_eq!(requests.len(), 1);
    let first_text = joined_request(&requests[0]);
    for expected in [
        "MIXED-CHILD-RESULT",
        "MIXED-REPLY-SUMMARY",
        "MIXED-REPLY-MESSAGE",
        "bg-mixed",
    ] {
        assert!(
            first_text.contains(expected),
            "{expected} was not injected into the request: {first_text}"
        );
    }

    let events = fixture
        .store
        .read_all_events("session:parent", "branch:main")
        .expect("branch events");
    let messages: Vec<_> = events
        .iter()
        .filter(|event| event.category == Category::ModelMessage)
        .collect();
    assert_eq!(messages.len(), 1, "one served reply");
    let consumed: Vec<_> = events
        .iter()
        .filter(|event| {
            event.category == Category::Branch && event.payload["kind"] == json!("async_consumed")
        })
        .collect();
    assert_eq!(consumed.len(), 3, "three consumption facts: {consumed:?}");
    let mut consumed_refs: Vec<String> = consumed
        .iter()
        .map(|event| {
            event.payload["receipt"]
                .as_str()
                .expect("receipt")
                .to_string()
        })
        .collect();
    consumed_refs.sort();
    let mut expected_refs = refs.clone();
    expected_refs.sort();
    assert_eq!(consumed_refs, expected_refs);
    for (offset, event) in consumed.iter().enumerate() {
        assert_eq!(
            event.watermark.durable_commit.transaction_id,
            messages[0].watermark.durable_commit.transaction_id,
            "consumption is in the reply's transaction"
        );
        assert_eq!(
            event.sequence,
            messages[0].sequence + 1 + offset as u64,
            "consumption events follow the model message in order"
        );
        assert_eq!(event.payload["requestId"], messages[0].payload["requestId"]);
    }
    let exec_acks = events
        .iter()
        .filter(|event| {
            event.payload["kind"] == json!("background_accepted")
                && event.payload["taskId"] == json!("bg-mixed")
        })
        .count();
    assert_eq!(exec_acks, 0, "the exec legacy ACK really failed");
    raw.execute_batch("DROP TRIGGER refuse_mixed_exec_accepted;")
        .expect("drop trigger");
    drop(raw);

    assert!(
        fixture.pending("turn:next").is_none(),
        "nothing already consumed is injected again, even after the failed exec ACK"
    );

    // A receipt that appears only after the first request still reaches the next request.
    let late = write_response(
        &fixture.store,
        &fixture.identity,
        &child_task,
        "op:late-reply",
        "LATE-REPLY-SUMMARY",
        "LATE-REPLY-MESSAGE",
    );
    let (late_text, late_refs) = fixture
        .pending("turn:next")
        .expect("the late receipt is offered");
    assert!(late_text.contains("LATE-REPLY-MESSAGE"), "{late_text}");
    assert!(
        !late_text.contains("MIXED-CHILD-RESULT")
            && !late_text.contains("MIXED-REPLY-MESSAGE")
            && !late_text.contains("bg-mixed"),
        "only the still-unconsumed receipt is injected: {late_text}"
    );
    assert_eq!(late_refs, vec![late.receipt.clone()]);

    let next_identity = fixture.identity.clone().with_turn("turn:next");
    fixture
        .store
        .record_turn_start(&next_identity, "turn:next", None)
        .expect("next turn recorded");
    let second = runner
        .run_turn(
            turn_request(
                &fixture.store,
                &next_identity,
                "submission:mixed-2",
                "read the late input",
            ),
            TurnControl::headless(CancelToken::new()),
        )
        .await
        .expect("the second turn succeeds");
    assert_eq!(second.answer, "second request received");
    let requests = provider.requests();
    assert_eq!(requests.len(), 2);
    let second_text = joined_request(&requests[1]);
    assert!(second_text.contains("LATE-REPLY-MESSAGE"), "{second_text}");
    for gone in ["MIXED-CHILD-RESULT", "MIXED-REPLY-MESSAGE", "bg-mixed"] {
        assert!(
            !second_text.contains(gone),
            "{gone} was replayed to the next request: {second_text}"
        );
    }
    assert!(
        fixture.pending("turn:next").is_none(),
        "the late receipt was consumed once and is not offered again"
    );
    let final_events = fixture
        .store
        .read_all_events("session:parent", "branch:main")
        .expect("branch events");
    let late_consumed = final_events
        .iter()
        .filter(|event| {
            event.payload["kind"] == json!("async_consumed")
                && event.payload["receipt"] == json!(late.receipt)
        })
        .count();
    assert_eq!(
        late_consumed, 1,
        "the late receipt has one consumption fact"
    );

    let root = fixture.root.clone();
    drop(runner);
    drop(provider);
    drop(fixture);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_refused_reply_commit_leaves_no_message_and_no_consumption_then_replays() {
    let fixture = ServiceFixture::new("pre-commit-kill", 2);
    let child_task = settled_child(&fixture, "PRE-COMMIT-CHILD").await;
    let exec_receipt = write_exec_terminal(
        &fixture.store,
        &fixture.identity,
        "bg-pre",
        &fixture.workspace,
    );
    let reply = write_response(
        &fixture.store,
        &fixture.identity,
        &child_task,
        "op:pre-reply",
        "PRE-COMMIT-REPLY",
        "pre-commit reply body",
    );
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(fixture.store.root()))
        .expect("raw connection");
    raw.execute_batch(
        "CREATE TRIGGER refuse_async_consumed BEFORE INSERT ON events \
         WHEN json_extract(NEW.envelope, '$.payload.kind') = 'async_consumed' \
         BEGIN SELECT RAISE(ABORT, 'consumption commit refused for this test'); END;",
    )
    .expect("consumption refusal trigger");

    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("this reply must not commit"),
    ])));
    let runner = scripted_runner(&fixture, Arc::clone(&provider));
    let result = runner
        .run_turn(
            turn_request(
                &fixture.store,
                &fixture.identity,
                "submission:pre-commit-1",
                "try to consume before the kill",
            ),
            TurnControl::headless(CancelToken::new()),
        )
        .await;
    assert!(
        result.is_err(),
        "a batch whose consumption cannot commit must fail: {result:?}"
    );
    let events = fixture
        .store
        .read_all_events("session:parent", "branch:main")
        .expect("branch events");
    assert_eq!(
        events
            .iter()
            .filter(|event| event.category == Category::ModelMessage)
            .count(),
        0,
        "the reply must not survive without its consumption fact"
    );
    assert_eq!(
        events
            .iter()
            .filter(|event| event.payload["kind"] == json!("async_consumed"))
            .count(),
        0,
        "no consumption fact was committed"
    );
    raw.execute_batch("DROP TRIGGER refuse_async_consumed;")
        .expect("drop trigger");
    drop(raw);
    drop(runner);
    drop(provider);
    let root = fixture.root.clone();
    drop(fixture);

    let reopened = open_store(&root, "pre-commit-kill");
    let inputs = reopened_inputs(&root, &reopened);
    let scope = ChildTurnScope {
        session_id: "session:parent".to_string(),
        branch_id: "branch:main".to_string(),
        turn_id: "turn:next".to_string(),
    };
    let adoption = ChildResultSource::adopted_for_turn(&*inputs, &scope)
        .expect("the unconsumed inputs are still offered after the failed commit");
    assert!(
        adoption.text.contains("PRE-COMMIT-CHILD"),
        "{}",
        adoption.text
    );
    assert!(
        adoption.text.contains("pre-commit reply body"),
        "{}",
        adoption.text
    );
    assert!(adoption.text.contains("bg-pre"), "{}", adoption.text);
    let mut refs = adoption.refs.clone();
    refs.sort();
    let mut expected = vec![format!("{child_task}@1"), exec_receipt, reply.receipt];
    expected.sort();
    assert_eq!(refs, expected, "all three receipts remain pending");
    assert!(
        reopened
            .task_results_unaccepted_in_scope("session:parent", "branch:main")
            .expect("unaccepted results")
            .iter()
            .any(|row| row.task_id == child_task),
        "the child result is still unaccepted after restart"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn committed_consumption_replays_after_restart_without_reinjecting_inputs() {
    let fixture = ServiceFixture::new("post-commit-restart", 2);
    let child_task = settled_child(&fixture, "POST-COMMIT-CHILD").await;
    let exec_receipt = write_exec_terminal(
        &fixture.store,
        &fixture.identity,
        "bg-post",
        &fixture.workspace,
    );
    let reply = write_response(
        &fixture.store,
        &fixture.identity,
        &child_task,
        "op:post-reply",
        "POST-COMMIT-REPLY",
        "post-commit reply body",
    );
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("committed answer"),
    ])));
    let runner = scripted_runner(&fixture, Arc::clone(&provider));
    let report = runner
        .run_turn(
            turn_request(
                &fixture.store,
                &fixture.identity,
                "submission:post-commit-1",
                "consume before restart",
            ),
            TurnControl::headless(CancelToken::new()),
        )
        .await
        .expect("the turn commits");
    assert_eq!(report.answer, "committed answer");
    assert!(
        fixture.pending("turn:next").is_none(),
        "all three inputs were consumed in the served batch"
    );
    let events = fixture
        .store
        .read_all_events("session:parent", "branch:main")
        .expect("branch events");
    assert!(
        events
            .iter()
            .any(|event| event.category == Category::ModelMessage),
        "the reply committed"
    );
    let consumed_count = events
        .iter()
        .filter(|event| event.payload["kind"] == json!("async_consumed"))
        .count();
    assert_eq!(consumed_count, 3);
    drop(runner);
    drop(provider);
    let root = fixture.root.clone();
    drop(fixture);

    let reopened = open_store(&root, "post-commit-restart");
    let events = reopened
        .read_all_events("session:parent", "branch:main")
        .expect("reopened events");
    for receipt in [
        format!("{child_task}@1"),
        exec_receipt.clone(),
        reply.receipt.clone(),
    ] {
        assert!(
            events.iter().any(|event| {
                event.payload["kind"] == json!("async_consumed")
                    && event.payload["receipt"] == json!(receipt)
            }),
            "consumption for {receipt} survives restart"
        );
    }
    let inputs = reopened_inputs(&root, &reopened);
    let scope = ChildTurnScope {
        session_id: "session:parent".to_string(),
        branch_id: "branch:main".to_string(),
        turn_id: "turn:next".to_string(),
    };
    assert!(
        ChildResultSource::adopted_for_turn(&*inputs, &scope).is_none(),
        "after restart the three projections filter the consumed facts"
    );
    assert!(reopened
        .task_results_unaccepted_in_scope("session:parent", "branch:main")
        .expect("unaccepted results")
        .is_empty());
    let child_state =
        read_task_branch(&reopened, "session:parent", "branch:main").expect("parent branch");
    assert!(
        child_state.consumed.contains(&reply.receipt),
        "the reply receipt is in the message lane's consumption set"
    );
    let exec_state = pet_harness::background_journal::read_exec_branch(
        &reopened,
        "session:parent",
        "branch:main",
    )
    .expect("exec branch");
    assert!(
        exec_state.consumed.contains(&exec_receipt),
        "the exec receipt is in the exec lane's consumption set"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 11. partial publication: a durable row is not a refusal
// ---------------------------------------------------------------------------

use pet_harness::task_messages::ChildRespondPort;
use pet_kernel::event::{ErrorClass, Outcome};
use pet_tools::tasks::{MessageDelivery, TaskRespond, TaskSend};

/// One branch-lane row as the log really holds it, published or not.
struct LaneRow {
    event_id: String,
    row_id: i64,
    sequence: i64,
    published_at: Option<String>,
    envelope: pet_kernel::event::EventEnvelope,
}

fn lane_rows(root: &Path, session: &str, branch: &str, kind: &str) -> Vec<LaneRow> {
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
        .expect("raw connection");
    let mut statement = raw
        .prepare(
            "SELECT event_id, row_id, sequence, envelope, published_at FROM events \
             WHERE session_id = ?1 AND branch_id = ?2 \
               AND json_extract(envelope, '$.payload.kind') = ?3 \
             ORDER BY sequence",
        )
        .expect("lane query");
    let rows = statement
        .query_map(rusqlite::params![session, branch, kind], |row| {
            let text: String = row.get(3)?;
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, i64>(1)?,
                row.get::<_, i64>(2)?,
                text,
                row.get::<_, Option<String>>(4)?,
            ))
        })
        .expect("lane rows")
        .collect::<Result<Vec<_>, rusqlite::Error>>()
        .expect("lane rows collected");
    rows.into_iter()
        .map(|(event_id, row_id, sequence, text, published_at)| LaneRow {
            event_id,
            row_id,
            sequence,
            published_at,
            envelope: serde_json::from_str(&text).expect("envelope decodes"),
        })
        .collect()
}

/// Refuses the publish step of one payload kind: the row stays durable and unpublished.
fn refuse_publish_of(root: &Path, kind: &str) -> rusqlite::Connection {
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
        .expect("raw connection");
    raw.execute_batch(&format!(
        "CREATE TRIGGER refuse_{} BEFORE UPDATE OF published_at ON events \
         WHEN json_extract(NEW.envelope, '$.payload.kind') = '{}' \
         BEGIN SELECT RAISE(ABORT, 'publish refused for this test'); END;",
        kind.replace(':', "_"),
        kind
    ))
    .expect("publish refusal trigger");
    raw
}

/// Refuses the append of one payload kind: nothing durable is written.
fn refuse_append_of(root: &Path, kind: &str) -> rusqlite::Connection {
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
        .expect("raw connection");
    raw.execute_batch(&format!(
        "CREATE TRIGGER refuse_{}_append BEFORE INSERT ON events \
         WHEN json_extract(NEW.envelope, '$.payload.kind') = '{}' \
         BEGIN SELECT RAISE(ABORT, 'append refused for this test'); END;",
        kind.replace(':', "_"),
        kind
    ))
    .expect("append refusal trigger");
    raw
}

/// A write whose publish step was refused is durable: the service reports it as written
/// (not as a refusal), and a later publish delivers it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_refused_publish_leaves_both_directions_durable_and_deliverable() {
    let fixture = ServiceFixture::new("publish-durable", 2);
    let task_id = fixture.spawn("child job").await;
    fixture.runner.wait_started(&task_id, 1).await;
    let ctx = fixture.runner.contexts(&task_id)[0].clone();

    let raw = refuse_publish_of(&fixture.root, "task_guidance");
    let guidance = fixture
        .send(
            &task_id,
            "guidance that survives a refused publish",
            None,
            "op:durable-send",
        )
        .expect("a durable write is not a refusal");
    assert_eq!(guidance.run_generation, 1);
    assert_eq!(
        guidance.delivery,
        MessageDelivery::Durable,
        "the store kept the row but its publish was refused"
    );
    let rows = lane_rows(
        &fixture.root,
        &ctx.child_session_id,
        &ctx.child_branch_id,
        "task_guidance",
    );
    assert_eq!(rows.len(), 1, "the message row is durable");
    assert!(
        rows[0].published_at.is_none(),
        "the refused publish left the row unpublished"
    );
    assert!(
        read_task_branch(&fixture.store, &ctx.child_session_id, &ctx.child_branch_id)
            .expect("child branch")
            .guidance
            .is_empty(),
        "an unpublished message is not projected to the child"
    );
    raw.execute_batch("DROP TRIGGER refuse_task_guidance;")
        .expect("drop trigger");

    // Another publisher (the branch's own next publish) makes the durable row visible.
    let tail = fixture
        .store
        .durable_high_watermark(&ctx.child_session_id, &ctx.child_branch_id)
        .expect("durable tail");
    fixture
        .store
        .publish_through(&ctx.child_session_id, &ctx.child_branch_id, tail)
        .expect("late publish");
    let child_state = read_task_branch(&fixture.store, &ctx.child_session_id, &ctx.child_branch_id)
        .expect("child branch");
    assert_eq!(
        child_state.guidance.len(),
        1,
        "a later publish delivers the durable message"
    );

    // The same operation on the same identity writes no second logical message.
    let retry = fixture
        .send(
            &task_id,
            "guidance that survives a refused publish",
            None,
            "op:durable-send",
        )
        .expect("the retry is idempotent and published");
    assert_eq!(retry.message_id, guidance.message_id);
    assert_eq!(retry.receipt, guidance.receipt);
    assert_eq!(
        retry.delivery,
        MessageDelivery::Published,
        "the retry finds the row published by the late publish"
    );
    assert_eq!(
        lane_rows(
            &fixture.root,
            &ctx.child_session_id,
            &ctx.child_branch_id,
            "task_guidance"
        )
        .len(),
        1,
        "a retry writes no second message"
    );

    // The response direction, on the parent's branch.
    let raw = refuse_publish_of(&fixture.root, "task_response");
    let reply = fixture
        .respond(
            &ctx,
            "finding",
            "a durable finding",
            "the finding survives a refused publish",
            "op:durable-respond",
        )
        .expect("a durable response is not a refusal");
    assert_eq!(reply.run_generation, 1);
    assert_eq!(reply.delivery, MessageDelivery::Durable);
    let rows = lane_rows(
        &fixture.root,
        "session:parent",
        "branch:main",
        "task_response",
    );
    assert_eq!(rows.len(), 1, "the response row is durable");
    assert!(
        rows[0].published_at.is_none(),
        "the response is unpublished"
    );
    assert!(
        read_task_branch(&fixture.store, "session:parent", "branch:main")
            .expect("parent branch")
            .responses
            .is_empty(),
        "an unpublished response is not projected to the parent"
    );
    raw.execute_batch("DROP TRIGGER refuse_task_response;")
        .expect("drop trigger");
    let tail = fixture
        .store
        .durable_high_watermark("session:parent", "branch:main")
        .expect("durable tail");
    fixture
        .store
        .publish_through("session:parent", "branch:main", tail)
        .expect("late publish");
    assert_eq!(
        read_task_branch(&fixture.store, "session:parent", "branch:main")
            .expect("parent branch")
            .responses
            .len(),
        1,
        "the late publish delivers the durable response"
    );
    let retry = fixture
        .respond(
            &ctx,
            "finding",
            "a durable finding",
            "the finding survives a refused publish",
            "op:durable-respond",
        )
        .expect("the retry is idempotent and published");
    assert_eq!(retry.response_id, reply.response_id);
    assert_eq!(retry.delivery, MessageDelivery::Published);
    assert_eq!(
        lane_rows(
            &fixture.root,
            "session:parent",
            "branch:main",
            "task_response"
        )
        .len(),
        1,
        "a retry writes no second response"
    );

    fixture.runner.finish(&task_id, committed("done"));
    let _ = fixture.background;
    let _ = fixture.inputs;
    let _ = fixture.tasks;
    let _ = fixture.store;
    let _ = std::fs::remove_dir_all(&fixture.root);
}

/// The tools say what really happened: a durable write is not `not_started`, and an append
/// that wrote nothing says so with the class of the failure, not of a permission refusal.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn the_send_tools_report_durable_unconfirmed_and_unwritten_truthfully() {
    let fixture = ServiceFixture::new("tool-delivery", 2);
    let task_id = fixture.spawn("child job").await;
    fixture.runner.wait_started(&task_id, 1).await;
    let ctx = fixture.runner.contexts(&task_id)[0].clone();

    let send_tool = TaskSend::new(Arc::new(TaskControlBridge::new(
        Arc::clone(&fixture.tasks),
        TaskWiring::default(),
    )));
    let send = |message: &str| {
        let tool = &send_tool;
        let ctx = fixture.tool_context();
        let arguments = json!({"taskId": task_id, "message": message});
        async move {
            let prepared = tool.prepare(&arguments, &ctx).expect("prepare");
            tool.execute(&prepared, ctx, CancelToken::new()).await
        }
    };

    // A durable write: the row exists, its publish was refused.
    let raw = refuse_publish_of(&fixture.root, "task_guidance");
    let execution = send("a durable guidance").await;
    assert_eq!(
        execution.outcome,
        Outcome::Failed,
        "an unwritten delivery is not a success: {}",
        execution.summary
    );
    assert!(
        execution.side_effect_started,
        "the message row was written; the tool must not claim nothing started: {}",
        execution.summary
    );
    assert!(
        !execution.summary.contains("was not written"),
        "a durable write is not 'not written': {}",
        execution.summary
    );
    let details = execution.details.clone().expect("details");
    assert_eq!(details["delivery"], json!("durable"));
    assert_eq!(details["retryIdempotent"], json!(false));
    assert!(
        !execution.summary.contains("writes nothing new"),
        "a new operation may write a new message: {}",
        execution.summary
    );
    assert!(
        execution
            .summary
            .contains("only a replay of the same operation is deduplicated"),
        "the summary names the real retry boundary: {}",
        execution.summary
    );
    let body: Value = serde_json::from_slice(execution.output.as_deref().expect("output"))
        .expect("durable output is JSON");
    assert_eq!(body["retryIdempotent"], json!(false));
    assert!(
        body["retryNote"]
            .as_str()
            .is_some_and(|note| note.contains("only a replay of the same operation")
                && note.contains("may write a new message")),
        "the output states the retry boundary: {body}"
    );
    raw.execute_batch("DROP TRIGGER refuse_task_guidance;")
        .expect("drop trigger");
    let tail = fixture
        .store
        .durable_high_watermark(&ctx.child_session_id, &ctx.child_branch_id)
        .expect("durable tail");
    fixture
        .store
        .publish_through(&ctx.child_session_id, &ctx.child_branch_id, tail)
        .expect("late publish");

    // An append that wrote nothing: `not_started`, and the class is the store's failure.
    let raw = refuse_append_of(&fixture.root, "task_guidance");
    let execution = send("a guidance the store refused").await;
    assert_eq!(execution.outcome, Outcome::NotStarted);
    assert!(!execution.side_effect_started);
    assert_eq!(execution.error_class, Some(ErrorClass::ExternalError));
    assert!(
        execution.summary.contains("not written"),
        "the summary states the truth: {}",
        execution.summary
    );
    assert_eq!(
        execution.details.expect("details")["delivery"],
        json!("not_written")
    );
    raw.execute_batch("DROP TRIGGER refuse_task_guidance_append;")
        .expect("drop trigger");
    assert_eq!(
        lane_rows(
            &fixture.root,
            &ctx.child_session_id,
            &ctx.child_branch_id,
            "task_guidance"
        )
        .len(),
        1,
        "the refused append wrote no row"
    );

    // The child's `task.respond` reports the same three states.
    let binding = ChildResponseBinding::of(&ctx);
    let respond_tool = TaskRespond::new(Arc::new(ChildRespondPort::new(
        Some(Arc::downgrade(&fixture.tasks)),
        binding.clone(),
    )));
    let child_ctx = ToolContext {
        identity: fixture
            .child_identity(&ctx)
            .with_operation("operation:respond-tool"),
        ..fixture.tool_context()
    };
    let raw = refuse_publish_of(&fixture.root, "task_response");
    let prepared = respond_tool
        .prepare(
            &json!({"kind": "blocker", "message": "a durable blocker"}),
            &child_ctx,
        )
        .expect("prepare");
    let execution = respond_tool
        .execute(&prepared, child_ctx.clone(), CancelToken::new())
        .await;
    assert_eq!(execution.outcome, Outcome::Failed);
    assert!(execution.side_effect_started);
    assert_eq!(
        execution.details.expect("details")["delivery"],
        json!("durable")
    );
    raw.execute_batch("DROP TRIGGER refuse_task_response;")
        .expect("drop trigger");
    let tail = fixture
        .store
        .durable_high_watermark("session:parent", "branch:main")
        .expect("durable tail");
    fixture
        .store
        .publish_through("session:parent", "branch:main", tail)
        .expect("late publish");

    let raw = refuse_append_of(&fixture.root, "task_response");
    let prepared = respond_tool
        .prepare(
            &json!({"kind": "progress", "message": "a progress the store refused"}),
            &child_ctx,
        )
        .expect("prepare");
    let execution = respond_tool
        .execute(&prepared, child_ctx, CancelToken::new())
        .await;
    assert_eq!(execution.outcome, Outcome::NotStarted);
    assert_eq!(execution.error_class, Some(ErrorClass::ExternalError));
    assert!(execution.summary.contains("not written"));
    raw.execute_batch("DROP TRIGGER refuse_task_response_append;")
        .expect("drop trigger");
    assert_eq!(
        lane_rows(
            &fixture.root,
            "session:parent",
            "branch:main",
            "task_response"
        )
        .len(),
        1,
        "the refused append wrote no second response"
    );

    fixture.runner.finish(&task_id, committed("done"));
    let _ = fixture.background;
    let _ = fixture.inputs;
    let _ = fixture.tasks;
    let _ = fixture.store;
    let _ = std::fs::remove_dir_all(&fixture.root);
}

/// The envelope belongs to the branch that carries it and to the instance writing it; the
/// sender's backend/session are provenance, never the envelope's identity.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn task_message_envelopes_name_the_target_scope_and_the_writing_instance() {
    let fixture = ServiceFixture::new("envelope-identity", 2);
    let task_id = fixture.spawn("child job").await;
    fixture.runner.wait_started(&task_id, 1).await;
    let ctx = fixture.runner.contexts(&task_id)[0].clone();
    let epoch = fixture.store.instance_epoch();

    // The real child runner writes its own events with `backend:child` on the child's
    // session; a response it sends is the parent branch's fact.
    let mut child = fixture.identity.clone();
    child.session_id = ctx.child_session_id.clone();
    child.branch_id = ctx.child_branch_id.clone();
    child.backend_id = "backend:child".to_string();
    child.instance_id = format!("instance:{epoch}");
    // A child turn id is `namespaced_child_id("turn", child_session, run)`: one colon. A turn
    // id that is not a namespaced id is a scope the identity rules cannot state, and the sender
    // is now stated as an identity, so the id has to be the one the runner really writes.
    child.turn_id = Some("turn:child-run-1".to_string());
    child.operation_id = Some("operation:respond-envelope".to_string());
    let binding = ChildResponseBinding::of(&ctx);
    fixture
        .tasks
        .respond_child(
            &binding,
            &TaskRespondCall {
                kind: "finding".to_string(),
                summary: "envelope".to_string(),
                message: "the envelope is the parent branch's".to_string(),
                identity: child.clone(),
                operation_id: child.operation_id.clone(),
            },
        )
        .expect("the child responds");

    let responses = lane_rows(
        &fixture.root,
        "session:parent",
        "branch:main",
        "task_response",
    );
    assert_eq!(responses.len(), 1);
    let envelope = &responses[0].envelope;
    assert_eq!(
        envelope.identity.backend_id, "backend:local-harness",
        "the response names the parent branch's history domain, not the child's backend"
    );
    assert_eq!(envelope.identity.instance_epoch, epoch);
    assert_eq!(envelope.identity.instance_id, format!("instance:{epoch}"));
    assert_eq!(envelope.identity.session_id, "session:parent");
    assert_eq!(envelope.identity.branch_id, "branch:main");
    assert_eq!(envelope.identity.turn_id.as_deref(), Some("turn:parent"));
    // The sender is named by the record's own provenance fields, not by the envelope: a closed
    // lane record carries `sourceKind`/`source` and the task, and the child's backend never
    // reaches the parent branch's fact.
    assert_eq!(envelope.payload["sourceKind"], json!("integration"));
    assert_eq!(envelope.payload["source"], json!("subagent"));
    assert_eq!(envelope.payload["taskId"], json!(task_id));
    let provenance: Identity = serde_json::from_value(envelope.payload["provenance"].clone())
        .expect("the response states the child that sent it");
    assert_eq!(
        provenance, child,
        "the sender's identity is the payload's, field for field"
    );
    assert_ne!(
        envelope.identity.backend_id, child.backend_id,
        "the child's backend stays the child's; the response is the parent branch's fact"
    );
    assert_ne!(envelope.identity.session_id, child.session_id);

    // Guidance: the parent writes onto the child's branch.
    fixture
        .send(
            &task_id,
            "guidance for the child branch",
            None,
            "op:envelope-send",
        )
        .expect("guidance is written");
    let guidance = lane_rows(
        &fixture.root,
        &ctx.child_session_id,
        &ctx.child_branch_id,
        "task_guidance",
    );
    assert_eq!(guidance.len(), 1);
    let envelope = &guidance[0].envelope;
    assert_eq!(envelope.identity.backend_id, "backend:child");
    assert_eq!(envelope.identity.instance_epoch, epoch);
    assert_eq!(envelope.identity.session_id, ctx.child_session_id);
    assert_eq!(envelope.identity.branch_id, ctx.child_branch_id);
    assert_eq!(envelope.payload["sourceKind"], json!("integration"));
    assert_eq!(envelope.payload["source"], json!("coordinator"));
    assert_eq!(
        envelope.payload["parentTurnId"],
        json!("turn:parent"),
        "the sending turn is the guidance's provenance"
    );
    assert_ne!(
        envelope.identity.session_id, fixture.identity.session_id,
        "the guidance belongs to the child's branch, not the sender's"
    );

    fixture.runner.finish(&task_id, committed("done"));
    let _ = fixture.background;
    let _ = fixture.inputs;
    let _ = fixture.tasks;
    let _ = fixture.store;
    let _ = std::fs::remove_dir_all(&fixture.root);
}

/// The sender is stated in the record, both directions, and a retried write is the same record.
///
/// The child writes its response with `backend:child` on its own session; the record lands on
/// the parent branch, whose envelope names the parent scope and the writing instance, so the
/// child is only recoverable from `provenance`. A retry has to find the record it already wrote
/// rather than write a second one, and a record from before the field existed must still read.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_task_message_states_its_sender_and_a_retry_is_the_same_record() {
    let fixture = ServiceFixture::new("sender-provenance", 2);
    let task_id = fixture.spawn("child job").await;
    fixture.runner.wait_started(&task_id, 1).await;
    let ctx = fixture.runner.contexts(&task_id)[0].clone();
    let epoch = fixture.store.instance_epoch();

    let mut child = fixture.identity.clone();
    child.session_id = ctx.child_session_id.clone();
    child.branch_id = ctx.child_branch_id.clone();
    child.backend_id = "backend:child".to_string();
    // A child turn id is `namespaced_child_id("turn", child_session, run)`: one colon. A turn
    // id that is not a namespaced id is a scope the identity rules cannot state, and the sender
    // is now stated as an identity, so the id has to be the one the runner really writes.
    child.turn_id = Some("turn:child-run-1".to_string());
    child.operation_id = Some("operation:respond-provenance".to_string());
    let binding = ChildResponseBinding::of(&ctx);
    let respond = || TaskRespondCall {
        kind: "finding".to_string(),
        summary: "the schema is missing".to_string(),
        message: "branch C cannot parse the schema".to_string(),
        identity: child.clone(),
        operation_id: child.operation_id.clone(),
    };
    let first = fixture
        .tasks
        .respond_child(&binding, &respond())
        .expect("the child responds");
    let retry = fixture
        .tasks
        .respond_child(&binding, &respond())
        .expect("a retried response is not refused");
    assert_eq!(
        first.response_id, retry.response_id,
        "a retry names the record it already wrote"
    );
    assert_eq!(first.receipt, retry.receipt);

    let responses = lane_rows(
        &fixture.root,
        "session:parent",
        "branch:main",
        "task_response",
    );
    assert_eq!(
        responses.len(),
        1,
        "the retry wrote no second record (delivery {:?}: {})",
        first.delivery,
        first.detail
    );
    let envelope = &responses[0].envelope;
    assert_eq!(
        envelope.identity.backend_id, "backend:local-harness",
        "the envelope names the parent branch's history domain, not the child's"
    );
    assert_eq!(envelope.identity.instance_epoch, epoch);
    assert_eq!(envelope.identity.session_id, "session:parent");
    assert_eq!(envelope.identity.branch_id, "branch:main");
    assert_eq!(envelope.identity.turn_id.as_deref(), Some("turn:parent"));

    let provenance: Identity = serde_json::from_value(envelope.payload["provenance"].clone())
        .expect("the record states a full sender identity");
    assert_eq!(
        provenance, child,
        "the sender is stated field for field: backend, session, branch, turn, operation"
    );
    assert_eq!(provenance.backend_id, "backend:child");
    assert_eq!(provenance.session_id, ctx.child_session_id);
    assert_eq!(provenance.branch_id, ctx.child_branch_id);
    assert_eq!(provenance.turn_id, child.turn_id);
    assert_eq!(
        provenance.operation_id.as_deref(),
        Some("operation:respond-provenance")
    );
    assert!(
        !responses[0].event_id.contains(&format!("instance:{epoch}")),
        "the event id is the same across instances (no epoch): {}",
        responses[0].event_id
    );

    // Guidance travels the other way: the parent writes onto the child's branch.
    let sent = fixture
        .send(&task_id, "check the schema first", None, "op:sender-send")
        .expect("guidance is written");
    let resent = fixture
        .send(&task_id, "check the schema first", None, "op:sender-send")
        .expect("a retried send is not refused");
    assert_eq!(
        sent.message_id, resent.message_id,
        "a retry names the record it already wrote"
    );
    let guidance = lane_rows(
        &fixture.root,
        &ctx.child_session_id,
        &ctx.child_branch_id,
        "task_guidance",
    );
    assert_eq!(guidance.len(), 1, "the retry wrote no second record");
    let envelope = &guidance[0].envelope;
    assert_eq!(envelope.identity.session_id, ctx.child_session_id);
    assert_eq!(envelope.identity.branch_id, ctx.child_branch_id);
    assert_eq!(envelope.identity.instance_epoch, epoch);
    let provenance: Identity = serde_json::from_value(envelope.payload["provenance"].clone())
        .expect("the guidance states its sender too");
    assert_eq!(
        provenance, fixture.identity,
        "the sender is the parent turn's scope, as the caller stated it"
    );
    assert_ne!(
        provenance.session_id, envelope.identity.session_id,
        "the sender's session is provenance, never the child branch's envelope"
    );

    // A record written before `provenance` existed has no key. It is still a record: the read
    // states `None` instead of inventing a sender or failing to decode the message. The row is
    // appended the way the older writer wrote it — editing it afterwards would (rightly) trip
    // the store's own row digest.
    let historical_id = "event:task-response-historical";
    let historical_envelope = Identity::new(
        fixture.store.profile_id(),
        &format!("instance:{epoch}"),
        epoch,
        "backend:local-harness",
        "session:parent",
        "branch:main",
    )
    .with_turn("turn:parent");
    let appended = fixture
        .store
        .append_events(vec![NewEvent::new(
            historical_id,
            Category::Branch,
            &historical_envelope,
            json!({
                "kind": "task_response",
                "taskId": task_id,
                "runGeneration": 1,
                "responseId": "response:historical",
                "responseKind": "progress",
                "summary": "written before provenance existed",
                "message": "the record has no provenance field",
                "parentTurnId": "turn:parent",
                "sourceKind": "integration",
                "source": "subagent",
            }),
        )])
        .expect("the historical record is written");
    fixture
        .store
        .publish_through("session:parent", "branch:main", appended[0].sequence)
        .expect("the historical record is published");
    let branch = read_task_branch(&fixture.store, "session:parent", "branch:main")
        .expect("the parent branch still reads");
    let historical = branch
        .responses
        .iter()
        .find(|fact| fact.response_id == "response:historical")
        .expect("the historical response is still readable");
    assert_eq!(
        historical.provenance, None,
        "an absent field stays absent instead of becoming a made-up sender"
    );
    assert_eq!(historical.message, "the record has no provenance field");
    assert!(!historical.accepted, "the message is still unread");
    let current = branch
        .responses
        .iter()
        .find(|fact| fact.response_id == first.response_id)
        .expect("the new record is read next to the old one");
    assert_eq!(
        current.provenance.as_ref(),
        Some(&child),
        "the new record states its sender next to a record that could not"
    );
    assert!(
        read_task_branch(&fixture.store, &ctx.child_session_id, &ctx.child_branch_id)
            .expect("the child branch still reads")
            .guidance[0]
            .provenance
            .is_some(),
        "a record written with the field keeps it"
    );

    fixture.runner.finish(&task_id, committed("done"));
    let _ = fixture.background;
    let _ = fixture.inputs;
    let _ = fixture.tasks;
    let _ = fixture.store;
    let _ = std::fs::remove_dir_all(&fixture.root);
}

/// An acceptance written after a restart names the instance that really wrote it.
#[test]
fn an_acceptance_after_restart_records_the_new_instance_epoch() {
    let root = temp_root("accept-epoch");
    let child = Identity::new(
        "profile:task-msg",
        "instance:1",
        1,
        "backend:child",
        "session:parent--child",
        "branch:child",
    );
    let parent = Identity::new(
        "profile:task-msg",
        "instance:1",
        1,
        "backend:local-harness",
        "session:parent",
        "branch:main",
    );
    {
        let store = open_store(&root, "accept-epoch");
        assert_eq!(store.instance_epoch(), 1);
        let messages = TaskMessages::new(store.clone());
        messages
            .guidance(&GuidanceRecord {
                sender: child.clone(),
                identity: child.clone(),
                task_id: "task:1".to_string(),
                run_generation: 1,
                message: "guidance before the restart".to_string(),
                parent_turn_id: "turn:parent".to_string(),
                operation_id: Some("op:epoch-guidance".to_string()),
            })
            .expect("guidance written");
        messages
            .response(&ResponseRecord {
                sender: parent.clone(),
                identity: parent.clone(),
                task_id: "task:1".to_string(),
                run_generation: 1,
                response_kind: "finding".to_string(),
                summary: "finding before the restart".to_string(),
                message: "a finding written before the restart".to_string(),
                parent_turn_id: "turn:parent".to_string(),
                operation_id: Some("op:epoch-response".to_string()),
            })
            .expect("response written");
    }

    let store = open_store(&root, "accept-epoch");
    assert_eq!(
        store.instance_epoch(),
        2,
        "reopening the store is a new instance"
    );
    let messages = TaskMessages::new(store.clone());
    let child_state = read_task_branch(&store, &child.session_id, &child.branch_id)
        .expect("child branch after restart");
    let parent_state = read_task_branch(&store, &parent.session_id, &parent.branch_id)
        .expect("parent branch after restart");
    let child_scope = Identity::new(
        store.profile_id(),
        &format!("instance:{}", store.instance_epoch()),
        store.instance_epoch(),
        "backend:local-harness",
        &child.session_id,
        &child.branch_id,
    )
    .with_turn("turn:child");
    let parent_scope = Identity::new(
        store.profile_id(),
        &format!("instance:{}", store.instance_epoch()),
        store.instance_epoch(),
        "backend:local-harness",
        &parent.session_id,
        &parent.branch_id,
    )
    .with_turn("turn:parent");
    messages
        .accept_guidance(
            &child_scope,
            "task:1",
            1,
            &child_state.guidance[0].message_id,
        )
        .expect("guidance accepted");
    messages
        .accept_response(
            &parent_scope,
            "task:1",
            1,
            &parent_state.responses[0].response_id,
        )
        .expect("response accepted");

    let guidance = lane_rows(&root, &child.session_id, &child.branch_id, "task_guidance");
    assert_eq!(
        guidance[0].envelope.identity.instance_epoch, 1,
        "the message keeps the instance that wrote it"
    );
    let accepted = lane_rows(
        &root,
        &child.session_id,
        &child.branch_id,
        "task_guidance_accepted",
    );
    assert_eq!(accepted.len(), 1);
    assert_eq!(
        accepted[0].envelope.identity.instance_epoch,
        store.instance_epoch(),
        "the acceptance names the instance that wrote it"
    );
    assert_eq!(
        accepted[0].envelope.identity.instance_id,
        format!("instance:{}", store.instance_epoch())
    );
    assert_eq!(
        accepted[0].envelope.identity.backend_id,
        "backend:local-harness"
    );
    let accepted = lane_rows(
        &root,
        &parent.session_id,
        &parent.branch_id,
        "task_response_accepted",
    );
    assert_eq!(accepted.len(), 1);
    assert_eq!(
        accepted[0].envelope.identity.instance_epoch,
        store.instance_epoch()
    );
    assert!(
        read_task_branch(&store, &child.session_id, &child.branch_id)
            .expect("child branch")
            .guidance[0]
            .accepted,
        "the acceptance is still read back"
    );
    let _ = store;
    let _ = std::fs::remove_dir_all(&root);
}

/// A clear boundary is keyed by `(session, profile, backend)`: the message rows must be the
/// writer's rows, or a clear silently misses them.
#[test]
fn a_history_clear_boundary_covers_the_message_rows_it_writes() {
    let root = temp_root("clear-boundary");
    let store = open_store(&root, "clear-boundary");
    let child = Identity::new(
        "profile:task-msg",
        "instance:1",
        1,
        "backend:child",
        "session:parent--child",
        "branch:child",
    );
    let writer = Identity::new(
        store.profile_id(),
        &format!("instance:{}", store.instance_epoch()),
        store.instance_epoch(),
        "backend:local-harness",
        "session:parent",
        "branch:main",
    )
    .with_turn("turn:parent");
    let messages = TaskMessages::new(store.clone());
    messages
        .guidance(&GuidanceRecord {
            sender: child.clone(),
            identity: child.clone(),
            task_id: "task:1".to_string(),
            run_generation: 1,
            message: "a message inside the cleared range".to_string(),
            parent_turn_id: "turn:parent".to_string(),
            operation_id: Some("op:clear-guidance".to_string()),
        })
        .expect("guidance written");
    messages
        .response(&ResponseRecord {
            sender: writer.clone(),
            identity: writer.clone(),
            task_id: "task:1".to_string(),
            run_generation: 1,
            response_kind: "progress".to_string(),
            summary: "a message inside the cleared range".to_string(),
            message: "a response inside the cleared range".to_string(),
            parent_turn_id: "turn:parent".to_string(),
            operation_id: Some("op:clear-response".to_string()),
        })
        .expect("response written");
    let response_rows = lane_rows(&root, "session:parent", "branch:main", "task_response");
    assert_eq!(response_rows.len(), 1);
    assert_eq!(
        lane_rows(&root, &child.session_id, &child.branch_id, "task_guidance").len(),
        1
    );

    store
        .invalidate_history_memory(&writer, "delete")
        .expect("the clear boundary is written");
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
        .expect("raw connection");
    let audit = pet_store::recovery::read_audit(&raw, 20).expect("audit rows");
    let invalidation = audit
        .iter()
        .find(|entry| entry.kind == "history_memory_invalidated")
        .expect("the clear records an audit boundary");
    let through = invalidation.detail["throughRowId"]
        .as_i64()
        .expect("throughRowId");
    assert!(
        through >= response_rows[0].row_id,
        "the clear covers the response row it wrote: through {through}, row {}",
        response_rows[0].row_id
    );
    let cutoffs = &invalidation.detail["branchCutoffs"];
    assert!(
        cutoffs["branch:main"].as_i64().unwrap_or_default() >= response_rows[0].sequence,
        "the branch cutoff covers the response sequence: {cutoffs}"
    );
    // A clear is a boundary, not a delete: the rows are still in the log.
    assert_eq!(
        lane_rows(&root, "session:parent", "branch:main", "task_response").len(),
        1
    );
    assert_eq!(
        lane_rows(&root, &child.session_id, &child.branch_id, "task_guidance").len(),
        1
    );
    let _ = store;
    let _ = std::fs::remove_dir_all(&root);
}

/// A read that fails after the write cannot become "nothing was written", and a retry still
/// writes no second logical message.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_read_failure_after_the_write_never_turns_a_written_message_into_a_refusal() {
    let fixture = ServiceFixture::new("read-back", 2);
    let task_id = fixture.spawn("child job").await;
    fixture.runner.wait_started(&task_id, 1).await;
    let ctx = fixture.runner.contexts(&task_id)[0].clone();
    let first = fixture
        .send(
            &task_id,
            "guidance with a broken read-back",
            None,
            "op:read-back",
        )
        .expect("the first send publishes");
    assert_eq!(first.delivery, MessageDelivery::Published);
    let rows = lane_rows(
        &fixture.root,
        &ctx.child_session_id,
        &ctx.child_branch_id,
        "task_guidance",
    );
    assert!(rows[0].published_at.is_some(), "the first send published");

    // The lane stops being decodable: the published row's digest no longer matches.
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(fixture.store.root()))
        .expect("raw connection");
    raw.execute_batch(&format!(
        "UPDATE events SET row_digest = 'sha256:corrupted' WHERE event_id = '{}'",
        rows[0].event_id
    ))
    .expect("corrupt the published row");
    assert!(
        read_task_branch(&fixture.store, &ctx.child_session_id, &ctx.child_branch_id).is_err(),
        "the lane read really fails"
    );

    let retry = fixture
        .send(
            &task_id,
            "guidance with a broken read-back",
            None,
            "op:read-back",
        )
        .expect("a write whose read failed is not a refusal");
    assert_eq!(retry.message_id, first.message_id);
    assert_eq!(
        retry.delivery,
        MessageDelivery::Unconfirmed,
        "the row exists; whether it is visible could not be read back"
    );
    assert_eq!(
        lane_rows(
            &fixture.root,
            &ctx.child_session_id,
            &ctx.child_branch_id,
            "task_guidance"
        )
        .len(),
        1,
        "the retry writes no second message"
    );
    let _ = fixture.background;
    let _ = fixture.inputs;
    let _ = fixture.tasks;
    let _ = fixture.store;
    let _ = std::fs::remove_dir_all(&fixture.root);
}

/// The internal wake is bound to the publication that made the fact visible.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn the_change_wake_fires_only_when_the_message_is_published() {
    let fixture = ServiceFixture::new("wake-publish", 2);
    let task_id = fixture.spawn("child job").await;
    fixture.runner.wait_started(&task_id, 1).await;
    let ctx = fixture.runner.contexts(&task_id)[0].clone();
    let changes = Arc::new(AtomicUsize::new(0));
    let counter = Arc::clone(&changes);
    fixture.tasks.observe_changes(Arc::new(move || {
        counter.fetch_add(1, Ordering::SeqCst);
    }));

    let raw = refuse_publish_of(&fixture.root, "task_response");
    let before = changes.load(Ordering::SeqCst);
    fixture
        .respond(
            &ctx,
            "progress",
            "unpublished",
            "a response nobody can read yet",
            "op:wake-durable",
        )
        .expect("the durable response is written");
    assert_eq!(
        changes.load(Ordering::SeqCst),
        before,
        "a message no reader can see must not wake a waiter"
    );
    raw.execute_batch("DROP TRIGGER refuse_task_response;")
        .expect("drop trigger");

    fixture
        .respond(
            &ctx,
            "progress",
            "published",
            "a response every reader can see",
            "op:wake-published",
        )
        .expect("the published response is written");
    assert!(
        changes.load(Ordering::SeqCst) > before,
        "a published message wakes the waiter"
    );

    fixture.runner.finish(&task_id, committed("done"));
    let _ = fixture.background;
    let _ = fixture.inputs;
    let _ = fixture.tasks;
    let _ = fixture.store;
    let _ = std::fs::remove_dir_all(&fixture.root);
}

// ---------------------------------------------------------------------------
// 12. lookup failure before append, and cross-operation retry semantics
// ---------------------------------------------------------------------------

fn total_event_count(root: &Path) -> i64 {
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
        .expect("raw connection");
    raw.query_row("SELECT COUNT(*) FROM events", [], |row| row.get(0))
        .expect("event count")
}

fn rows_for_event(root: &Path, event_id: &str) -> i64 {
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
        .expect("raw connection");
    raw.query_row(
        "SELECT COUNT(*) FROM events WHERE event_id = ?1",
        [event_id],
        |row| row.get(0),
    )
    .expect("event rows")
}

/// Writes a row the store cannot decode under `event_id`, left unpublished so branch reads
/// (which only see published history) succeed while a lookup of that id fails.
fn inject_unreadable_unpublished_event(root: &Path, session: &str, branch: &str, event_id: &str) {
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
        .expect("raw connection");
    raw.execute(
        "INSERT INTO events (session_id, branch_id, sequence, event_id, category, recorded_at, \
         durable_at, published_at, transaction_id, envelope, row_digest) \
         SELECT ?1, ?2, COALESCE(MAX(sequence), 0) + 1, ?3, 'branch', ?4, ?4, NULL, \
                'tx:injected-corrupt-row', '{}', 'sha256:corrupted' \
         FROM events WHERE session_id = ?1 AND branch_id = ?2",
        rusqlite::params![session, branch, event_id, "2026-12-21T00:00:00.000Z"],
    )
    .expect("unreadable unpublished row inserted");
}

fn remove_event(root: &Path, event_id: &str) {
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
        .expect("raw connection");
    raw.execute("DELETE FROM events WHERE event_id = ?1", [event_id])
        .expect("injected row removed");
}

/// The deterministic id the real send will derive, read off a scratch store with the same
/// profile, target scope and message.
fn derived_guidance_event_id(
    fixture: &ServiceFixture,
    ctx: &ChildRunContext,
    task_id: &str,
    message: &str,
    operation: &str,
) -> String {
    let scratch_root = temp_root("lookup-fail-derive");
    let scratch_store = open_store(&scratch_root, "lookup-fail-derive");
    let mut target = fixture.identity.clone();
    target.session_id = ctx.child_session_id.clone();
    target.branch_id = ctx.child_branch_id.clone();
    target.turn_id = None;
    target.request_id = None;
    target.operation_id = None;
    let write = TaskMessages::new(scratch_store.clone())
        .guidance_write(&GuidanceRecord {
            identity: target,
            sender: fixture.identity.clone(),
            task_id: task_id.to_string(),
            run_generation: ctx.run_generation,
            message: message.to_string(),
            parent_turn_id: "turn:parent".to_string(),
            operation_id: Some(operation.to_string()),
        })
        .expect("the scratch write derives the deterministic event id");
    let event_id = write.fact.event_id;
    drop(scratch_store);
    let _ = std::fs::remove_dir_all(&scratch_root);
    event_id
}

/// When the first lookup of the message id fails, the append never runs; a branch read that
/// succeeds without showing the message must not be turned into `Durable`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_failed_first_lookup_without_an_append_is_unconfirmed_not_durable() {
    let fixture = ServiceFixture::new("lookup-fail", 2);
    let task_id = fixture.spawn("child job").await;
    fixture.runner.wait_started(&task_id, 1).await;
    let ctx = fixture.runner.contexts(&task_id)[0].clone();
    let message = "guidance whose first lookup fails";
    let operation = "op:lookup-fail";
    let event_id = derived_guidance_event_id(&fixture, &ctx, &task_id, message, operation);
    inject_unreadable_unpublished_event(
        &fixture.root,
        &ctx.child_session_id,
        &ctx.child_branch_id,
        &event_id,
    );
    assert_eq!(
        rows_for_event(&fixture.root, &event_id),
        1,
        "the injected row is the one the lookup will fail on"
    );
    let events_before = total_event_count(&fixture.root);
    assert!(
        read_task_branch(&fixture.store, &ctx.child_session_id, &ctx.child_branch_id)
            .expect("the branch read skips unpublished rows")
            .guidance
            .is_empty(),
        "the injected row is invisible to the branch read"
    );

    let reply = fixture
        .send(&task_id, message, None, operation)
        .expect("a write whose first lookup failed is not a refusal");
    assert_eq!(
        reply.delivery,
        MessageDelivery::Unconfirmed,
        "the append never ran and the read does not show the message: {}",
        reply.detail
    );
    assert!(
        reply
            .detail
            .contains("whether a durable row exists is unconfirmed"),
        "the detail states what is missing: {}",
        reply.detail
    );
    assert_eq!(
        total_event_count(&fixture.root),
        events_before,
        "the failed lookup skipped the append"
    );
    assert_eq!(
        rows_for_event(&fixture.root, &event_id),
        1,
        "no second row was appended for this message"
    );
    let state = read_task_branch(&fixture.store, &ctx.child_session_id, &ctx.child_branch_id)
        .expect("the second branch read succeeds");
    assert!(
        state.guidance.is_empty(),
        "no message is visible at the second branch read: {:?}",
        state.guidance
    );

    remove_event(&fixture.root, &event_id);
    fixture.runner.finish(&task_id, committed("done"));
    let _ = fixture.background;
    let _ = fixture.inputs;
    let _ = fixture.tasks;
    let _ = fixture.store;
    let _ = std::fs::remove_dir_all(&fixture.root);
}

async fn execute_send(
    tool: &TaskSend,
    ctx: ToolContext,
    task_id: &str,
    message: &str,
) -> ToolExecution {
    let arguments = json!({"taskId": task_id, "message": message});
    let prepared = tool.prepare(&arguments, &ctx).expect("prepare");
    tool.execute(&prepared, ctx, CancelToken::new()).await
}

async fn execute_respond(
    tool: &TaskRespond,
    ctx: ToolContext,
    kind: &str,
    summary: &str,
    message: &str,
) -> ToolExecution {
    let arguments = json!({"kind": kind, "summary": summary, "message": message});
    let prepared = tool.prepare(&arguments, &ctx).expect("prepare");
    tool.execute(&prepared, ctx, CancelToken::new()).await
}

fn execution_json(execution: &ToolExecution) -> Value {
    serde_json::from_slice(execution.output.as_deref().expect("tool output"))
        .expect("tool output is JSON")
}

/// Each new tool call gets a new operation id, and a message id includes it: two operations with
/// the same arguments write two messages, and the tool must not promise otherwise. Replaying the
/// same operation still finds the one record it wrote.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cross_operation_message_tools_never_promise_idempotence_and_same_operation_replays() {
    let fixture = ServiceFixture::new("retry-semantics", 2);
    let task_id = fixture.spawn("child job").await;
    fixture.runner.wait_started(&task_id, 1).await;
    let ctx = fixture.runner.contexts(&task_id)[0].clone();

    let send_tool = TaskSend::new(Arc::new(TaskControlBridge::new(
        Arc::clone(&fixture.tasks),
        TaskWiring::default(),
    )));
    let send_ctx = |operation: &str| ToolContext {
        identity: fixture.identity.clone().with_operation(operation),
        ..fixture.tool_context()
    };
    let guidance = "same guidance under two operations";
    let first = execute_send(
        &send_tool,
        send_ctx("operation:turn-1-1"),
        &task_id,
        guidance,
    )
    .await;
    let second = execute_send(
        &send_tool,
        send_ctx("operation:turn-1-2"),
        &task_id,
        guidance,
    )
    .await;
    for execution in [&first, &second] {
        let body = execution_json(execution);
        assert_eq!(body["delivery"], json!("published"), "{body}");
        assert_eq!(body["retryIdempotent"], json!(false), "{body}");
        let note = body["retryNote"]
            .as_str()
            .expect("the output states the retry boundary");
        assert!(
            note.contains("only a replay of the same operation is deduplicated"),
            "{note}"
        );
        assert!(note.contains("may write a new message"), "{note}");
        assert!(
            !execution.summary.contains("writes nothing new"),
            "a new operation may write a new message: {}",
            execution.summary
        );
        assert!(
            execution
                .summary
                .contains("only a replay of the same operation is deduplicated"),
            "the summary states the retry boundary: {}",
            execution.summary
        );
        let details = execution.details.clone().expect("details");
        assert_eq!(details["delivery"], json!("published"));
        assert_eq!(details["retryIdempotent"], json!(false));
    }
    let first_id = execution_json(&first)["messageId"]
        .as_str()
        .expect("first message id")
        .to_string();
    let second_id = execution_json(&second)["messageId"]
        .as_str()
        .expect("second message id")
        .to_string();
    assert_ne!(first_id, second_id, "a new operation is a new message");
    let rows = lane_rows(
        &fixture.root,
        &ctx.child_session_id,
        &ctx.child_branch_id,
        "task_guidance",
    );
    assert_eq!(
        rows.len(),
        2,
        "two operations wrote two durable guidance facts"
    );
    let mut written: Vec<String> = rows
        .iter()
        .map(|row| {
            row.envelope.payload["messageId"]
                .as_str()
                .expect("message id in the row")
                .to_string()
        })
        .collect();
    written.sort();
    let mut returned = vec![first_id.clone(), second_id.clone()];
    returned.sort();
    assert_eq!(
        written, returned,
        "the reported ids are the facts in the log"
    );

    let replay = execute_send(
        &send_tool,
        send_ctx("operation:turn-1-1"),
        &task_id,
        guidance,
    )
    .await;
    assert_eq!(execution_json(&replay)["messageId"], json!(first_id));
    assert_eq!(
        lane_rows(
            &fixture.root,
            &ctx.child_session_id,
            &ctx.child_branch_id,
            "task_guidance"
        )
        .len(),
        2,
        "replaying the same operation writes no third guidance fact"
    );

    // The child -> parent direction renders through the same answer.
    let respond_tool = TaskRespond::new(Arc::new(ChildRespondPort::new(
        Some(Arc::downgrade(&fixture.tasks)),
        ChildResponseBinding::of(&ctx),
    )));
    let respond_ctx = |operation: &str| ToolContext {
        identity: fixture.child_identity(&ctx).with_operation(operation),
        ..fixture.tool_context()
    };
    let response_message = "same response under two operations";
    let first_reply = execute_respond(
        &respond_tool,
        respond_ctx("operation:child-1-1"),
        "progress",
        "step",
        response_message,
    )
    .await;
    let second_reply = execute_respond(
        &respond_tool,
        respond_ctx("operation:child-1-2"),
        "progress",
        "step",
        response_message,
    )
    .await;
    for execution in [&first_reply, &second_reply] {
        let body = execution_json(execution);
        assert_eq!(body["delivery"], json!("published"), "{body}");
        assert_eq!(body["retryIdempotent"], json!(false), "{body}");
        assert!(
            body["retryNote"]
                .as_str()
                .is_some_and(|note| note.contains("may write a new message")),
            "{body}"
        );
        assert!(
            !execution.summary.contains("writes nothing new"),
            "a new operation may write a new response: {}",
            execution.summary
        );
        assert!(
            execution
                .summary
                .contains("only a replay of the same operation is deduplicated"),
            "the summary states the retry boundary: {}",
            execution.summary
        );
        assert_eq!(
            execution.details.clone().expect("details")["retryIdempotent"],
            json!(false)
        );
    }
    let first_response = execution_json(&first_reply)["responseId"]
        .as_str()
        .expect("first response id")
        .to_string();
    let second_response = execution_json(&second_reply)["responseId"]
        .as_str()
        .expect("second response id")
        .to_string();
    assert_ne!(
        first_response, second_response,
        "a new operation is a new response"
    );
    let response_rows = lane_rows(
        &fixture.root,
        "session:parent",
        "branch:main",
        "task_response",
    );
    assert_eq!(
        response_rows.len(),
        2,
        "two operations wrote two durable response facts"
    );
    let mut written_responses: Vec<String> = response_rows
        .iter()
        .map(|row| {
            row.envelope.payload["responseId"]
                .as_str()
                .expect("response id in the row")
                .to_string()
        })
        .collect();
    written_responses.sort();
    let mut returned_responses = vec![first_response.clone(), second_response.clone()];
    returned_responses.sort();
    assert_eq!(written_responses, returned_responses);

    let replay_reply = execute_respond(
        &respond_tool,
        respond_ctx("operation:child-1-1"),
        "progress",
        "step",
        response_message,
    )
    .await;
    assert_eq!(
        execution_json(&replay_reply)["responseId"],
        json!(first_response)
    );
    assert_eq!(
        lane_rows(
            &fixture.root,
            "session:parent",
            "branch:main",
            "task_response"
        )
        .len(),
        2,
        "replaying the same operation writes no third response fact"
    );

    fixture.runner.finish(&task_id, committed("done"));
    let _ = fixture.background;
    let _ = fixture.inputs;
    let _ = fixture.tasks;
    let _ = fixture.store;
    let _ = std::fs::remove_dir_all(&fixture.root);
}
