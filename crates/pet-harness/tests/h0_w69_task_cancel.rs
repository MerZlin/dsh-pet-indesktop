//! H0-W69-D1: the product's **per-child** stop, and the child's own tool log.
//!
//! W68-D1/D2 left two boundaries open and this file is what closes them:
//!
//! 1. *A child could only be stopped together with its parent turn.* The model had a
//!    `task.cancel` tool; the product had nothing, so the row's "cancel" stopped the whole turn.
//!    `TaskService::cancel_child` is that missing verb — one child, never the turn.
//! 2. *A child's own tool calls were invisible*: the parent only ever got a summary and a
//!    reference. `TaskService::child_view` answers with the four facts a row can show (name,
//!    normalised target, outcome, duration) and never with the arguments.
//!
//! Six cases, each of which fails when a rule is broken rather than when a number moves:
//!
//! 1. a per-child stop settles **that** child and leaves its sibling running;
//! 2. a runner that ignores its token is still recorded (never left looking busy), and the
//!    answer says the drain timed out rather than pretending the child confirmed;
//! 3. a cancel from another turn is refused and changes nothing;
//! 4. a child that had already settled is refused with its own phase;
//! 5. an id nobody knows is refused, not invented;
//! 6. a real child's tool calls are readable, and they carry no arguments.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::json;

use pet_harness::tasks::{
    ChildRunContext, ChildRunOutcome, ChildRunner, ParentScope, RegisteredProcess, ResultKind,
    SpawnRequest, TaskBudget, TaskConfig, TaskError, TaskService, WorkspaceMode,
    SUBTASK_CANCEL_DRAIN,
};
use pet_kernel::event::{EffectClass, TargetKind, VersionState};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, FinishReason, ModelCapabilities, ModelLimits, PreparedCall,
    Provider, ProviderError, ProviderOutcome, ProviderRequest, ProviderSink, RecheckOutcome,
    TargetObservation, Tool, ToolContext, ToolDescriptor, ToolExecution, ToolRegistry, Usage,
};
use pet_kernel::CancelToken;
use pet_loop::{LoopConfig, RefusingBroker};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};

const PARENT_TURN: &str = "turn:parent";
const PARENT_SESSION: &str = "session:parent";

// ---------------------------------------------------------------------------
// helpers
// ---------------------------------------------------------------------------

fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-w69-d1-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(dir.join("workspace")).expect("workspace");
    dir
}

fn open_store(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:w69",
        1,
    ))
    .expect("store opens")
}

fn scope(workspace: &Path) -> ParentScope {
    ParentScope::turn(PARENT_TURN, PARENT_SESSION, workspace, 16)
}

fn request(task: &str) -> SpawnRequest {
    SpawnRequest {
        task: task.to_string(),
        workspace_mode: WorkspaceMode::ReadOnly,
        allowed_paths: Vec::new(),
        budget: TaskBudget::requests(4),
        deadline_ms: None,
        role_id: None,
        detach: false,
    }
}

async fn wait_until(mut condition: impl FnMut() -> bool, label: &str) {
    let deadline = Instant::now() + Duration::from_secs(20);
    while Instant::now() < deadline {
        if condition() {
            return;
        }
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
    panic!("timed out waiting for {label}");
}

fn phase_of(service: &Arc<TaskService>, task_id: &str) -> String {
    service
        .child(task_id)
        .map(|child| child.phase.as_str().to_string())
        .unwrap_or_else(|| "<gone>".to_string())
}

// ---------------------------------------------------------------------------
// runners
// ---------------------------------------------------------------------------

/// Sleeps until its token is tripped, then reports the stop itself — the well-behaved child.
struct WaitingRunner;

impl ChildRunner for WaitingRunner {
    fn run(&self, _ctx: ChildRunContext, cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async move {
            let deadline = Instant::now() + Duration::from_secs(60);
            while !cancel.is_cancelled() {
                if Instant::now() > deadline {
                    return ChildRunOutcome::failed("nobody ever cancelled this child");
                }
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
            ChildRunOutcome::cancelled("stopped as soon as it was asked")
        })
    }
}

/// Finishes immediately with a committed answer.
struct QuickRunner;

impl ChildRunner for QuickRunner {
    fn run(&self, _ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async move {
            let mut outcome = ChildRunOutcome::failed("");
            outcome.kind = ResultKind::Committed;
            outcome.summary = "the child did its one job".to_string();
            outcome
        })
    }
}

struct ChildProcess {
    child: Mutex<std::process::Child>,
    command: String,
}

impl RegisteredProcess for ChildProcess {
    fn terminate(&self) -> bool {
        let mut child = self.child.lock().expect("child process");
        let _ = child.kill();
        let _ = child.wait();
        true
    }

    fn stopped(&self) -> bool {
        let mut child = self.child.lock().expect("child process");
        matches!(child.try_wait(), Ok(Some(_)))
    }

    fn describe(&self) -> String {
        self.command.clone()
    }
}

fn probe_command() -> std::process::Command {
    let mut command = if cfg!(windows) {
        let mut command = std::process::Command::new("cmd");
        command.args(["/c", "ping", "-n", "120", "127.0.0.1"]);
        command
    } else {
        let mut command = std::process::Command::new("sleep");
        command.arg("120");
        command
    };
    command.stdout(std::process::Stdio::null());
    command.stderr(std::process::Stdio::null());
    command
}

/// Starts a real probe process and then ignores its cancel token — the runner a drain bound
/// exists for.
struct StubbornRunner {
    started: AtomicUsize,
}

impl StubbornRunner {
    fn new() -> Arc<StubbornRunner> {
        Arc::new(StubbornRunner {
            started: AtomicUsize::new(0),
        })
    }
}

impl ChildRunner for StubbornRunner {
    fn run(&self, ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async move {
            self.started.fetch_add(1, Ordering::SeqCst);
            let child = match probe_command().spawn() {
                Ok(child) => child,
                Err(error) => {
                    return ChildRunOutcome::failed(format!("the probe did not start: {error}"))
                }
            };
            let pid = child.id();
            ctx.processes.register(
                ctx.task_id.clone(),
                Arc::new(ChildProcess {
                    child: Mutex::new(child),
                    command: format!("probe {pid}"),
                }),
            );
            // Deliberately deaf, like the W68 deadline case: a runner that honours its token is
            // the easy case.
            tokio::time::sleep(Duration::from_secs(60)).await;
            ChildRunOutcome::failed("waited the whole minute")
        })
    }
}

// ---------------------------------------------------------------------------
// 1. a per-child stop settles that child and leaves its sibling alone
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_per_child_cancel_stops_only_the_child_it_names() {
    let root = temp_dir("one-child");
    let workspace = root.join("workspace");
    let service = TaskService::new(
        TaskConfig::new(4),
        Arc::new(WaitingRunner),
        root.join("tasks"),
    );
    let scope = scope(&workspace);
    let first = service
        .spawn(&scope, request("first job"))
        .await
        .expect("spawned");
    let second = service
        .spawn(&scope, request("second job"))
        .await
        .expect("spawned");
    wait_until(
        || {
            phase_of(&service, &first.task_id) == "running"
                && phase_of(&service, &second.task_id) == "running"
        },
        "both children to run",
    )
    .await;

    let outcome = service
        .cancel_child(
            PARENT_TURN,
            PARENT_SESSION,
            &first.task_id,
            "user_stop_child",
        )
        .await
        .expect("the parent may stop its own child");
    assert!(outcome.accepted, "the stop is accepted: {outcome:?}");
    assert_eq!(outcome.reason, "cancel_requested", "{outcome:?}");
    assert!(outcome.cancel_requested, "{outcome:?}");
    assert!(
        outcome.settled,
        "the child it names has a terminal record: {outcome:?}"
    );
    assert!(outcome.drained, "and it settled itself: {outcome:?}");
    assert!(outcome.quiescent, "{outcome:?}");
    assert_eq!(outcome.phase_before, "running");
    assert_eq!(outcome.phase, "settled");

    let stopped = service.child(&first.task_id).expect("the child exists");
    let result = stopped.result.clone().expect("a result");
    assert_eq!(
        result.kind,
        ResultKind::Cancelled,
        "the user's stop is a cancel: {result:?}"
    );
    assert!(
        result.summary.contains("asked"),
        "and the child's own words survive: {}",
        result.summary
    );

    // The sibling was not touched: this is the whole point of the verb.
    assert_eq!(
        phase_of(&service, &second.task_id),
        "running",
        "stopping one child must not stop the other"
    );
    assert!(
        service
            .child(&second.task_id)
            .expect("sibling")
            .result
            .is_none(),
        "and must not give the sibling a result it never produced"
    );

    let report = service.cancel_parent(PARENT_TURN).await;
    assert!(report.quiescent, "the turn drains afterwards: {report:?}");
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 2. a runner that ignores its token is still recorded
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_child_that_ignores_the_stop_is_recorded_instead_of_left_looking_busy() {
    let root = temp_dir("stubborn");
    let workspace = root.join("workspace");
    let runner = StubbornRunner::new();
    let service = TaskService::new(
        TaskConfig::new(2),
        Arc::clone(&runner) as Arc<dyn ChildRunner>,
        root.join("tasks"),
    );
    let scope = scope(&workspace);
    let receipt = service
        .spawn(&scope, request("hold the probe open"))
        .await
        .expect("spawned");
    wait_until(
        || runner.started.load(Ordering::SeqCst) == 1,
        "the child to start",
    )
    .await;

    let started = Instant::now();
    let outcome = service
        .cancel_child(
            PARENT_TURN,
            PARENT_SESSION,
            &receipt.task_id,
            "user_stop_child",
        )
        .await
        .expect("the parent may stop its own child");
    let elapsed = started.elapsed();

    assert!(outcome.accepted, "{outcome:?}");
    assert!(
        !outcome.drained,
        "a runner that never came back did not confirm anything: {outcome:?}"
    );
    assert!(
        elapsed >= SUBTASK_CANCEL_DRAIN && elapsed < SUBTASK_CANCEL_DRAIN * 2,
        "the answer is bounded by the drain, not by the runner's own patience: {elapsed:?}"
    );
    assert!(
        outcome.settled,
        "it still gets a terminal record, because a row that keeps saying 'running' after the \
         user pressed stop is the fake busy this lane exists to end: {outcome:?}"
    );
    assert!(
        outcome.note.contains("did not settle within"),
        "and the note says the drain timed out: {}",
        outcome.note
    );
    let result = service
        .child(&receipt.task_id)
        .and_then(|child| child.result)
        .expect("a result");
    assert_eq!(
        result.kind,
        ResultKind::Cancelled,
        "no process of it survives, so it is `cancelled` — not `failed` and not `unknown`: {result:?}"
    );
    assert!(
        result
            .summary
            .contains("no process of it is running any more"),
        "and the summary says what was proven: {}",
        result.summary
    );
    assert_eq!(
        service.processes().still_running(),
        Vec::<String>::new(),
        "the probe the child started was ended by the same stop"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 3. a cancel from another turn is refused and changes nothing
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_cancel_from_another_turn_is_refused_and_stops_nothing() {
    let root = temp_dir("cross-turn");
    let workspace = root.join("workspace");
    let service = TaskService::new(
        TaskConfig::new(2),
        Arc::new(WaitingRunner),
        root.join("tasks"),
    );
    let scope = scope(&workspace);
    let receipt = service
        .spawn(&scope, request("first job"))
        .await
        .expect("spawned");
    wait_until(
        || phase_of(&service, &receipt.task_id) == "running",
        "the child",
    )
    .await;

    let refusal = service
        .cancel_child(
            "turn:somebody-else",
            PARENT_SESSION,
            &receipt.task_id,
            "user_stop_child",
        )
        .await
        .expect_err("a child belongs to exactly one parent turn");
    let sentence = refusal.to_string();
    match refusal {
        TaskError::NotYourChild {
            task_id,
            parent_turn_id,
        } => {
            assert_eq!(task_id, receipt.task_id);
            assert_eq!(parent_turn_id, PARENT_TURN);
        }
        other => panic!("expected a cross-turn refusal, got {other:?}"),
    }
    assert!(
        sentence.contains("can only be read or stopped by the turn"),
        "the refusal says why, in one sentence: {sentence}"
    );

    // Same turn id, another session: still not the owner.
    let refusal = service
        .cancel_child(
            PARENT_TURN,
            "session:elsewhere",
            &receipt.task_id,
            "user_stop_child",
        )
        .await
        .expect_err("the parent session is part of the ownership proof");
    assert!(
        matches!(refusal, TaskError::NotYourChild { .. }),
        "{refusal:?}"
    );

    // Nothing was cancelled: the child is still running and can still be stopped by its owner.
    assert_eq!(phase_of(&service, &receipt.task_id), "running");
    assert!(
        service
            .child(&receipt.task_id)
            .and_then(|c| c.result)
            .is_none(),
        "a refused cancel must not write a result"
    );
    let outcome = service
        .cancel_child(
            PARENT_TURN,
            PARENT_SESSION,
            &receipt.task_id,
            "user_stop_child",
        )
        .await
        .expect("the owner can still stop it");
    assert!(outcome.settled, "{outcome:?}");
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 4. a child that already settled is refused with its own phase
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_settled_child_is_refused_with_the_phase_it_already_has() {
    let root = temp_dir("settled");
    let workspace = root.join("workspace");
    let service = TaskService::new(
        TaskConfig::new(2),
        Arc::new(QuickRunner),
        root.join("tasks"),
    );
    let scope = scope(&workspace);
    let receipt = service
        .spawn(&scope, request("one job"))
        .await
        .expect("spawned");
    wait_until(
        || phase_of(&service, &receipt.task_id) == "settled",
        "the child to finish",
    )
    .await;

    let outcome = service
        .cancel_child(
            PARENT_TURN,
            PARENT_SESSION,
            &receipt.task_id,
            "user_stop_child",
        )
        .await
        .expect("readable refusal, not an error");
    assert!(
        !outcome.accepted,
        "nothing was stopped: it had already finished: {outcome:?}"
    );
    assert_eq!(outcome.reason, "already_settled");
    assert!(
        !outcome.cancel_requested,
        "no cancel was issued: {outcome:?}"
    );
    assert_eq!(outcome.phase_before, "settled");
    assert_eq!(outcome.phase, "settled");
    assert!(
        outcome.note.contains("committed"),
        "the refusal names how it had settled: {}",
        outcome.note
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 5. an id nobody knows is refused, not invented
// ---------------------------------------------------------------------------

#[tokio::test]
async fn an_unknown_task_is_refused_rather_than_invented() {
    let root = temp_dir("unknown");
    let workspace = root.join("workspace");
    let service = TaskService::new(
        TaskConfig::new(2),
        Arc::new(QuickRunner),
        root.join("tasks"),
    );
    let scope = scope(&workspace);
    let receipt = service
        .spawn(&scope, request("one job"))
        .await
        .expect("spawned");
    wait_until(
        || phase_of(&service, &receipt.task_id) == "settled",
        "the child to finish",
    )
    .await;

    let refusal = service
        .cancel_child(
            PARENT_TURN,
            PARENT_SESSION,
            "task:never-existed",
            "user_stop_child",
        )
        .await
        .expect_err("there is no such child");
    assert!(
        matches!(&refusal, TaskError::UnknownTask(id) if id == "task:never-existed"),
        "{refusal:?}"
    );
    assert!(
        service.child_view("task:never-existed").is_none(),
        "and reading it invents nothing either"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 6. the child's own tool calls are readable — and carry no arguments
// ---------------------------------------------------------------------------

const LIMITS: ModelLimits = ModelLimits {
    context_window: 131_072,
    max_output_tokens: 8_192,
};

/// Asks for one `fs.read` call, then answers.
struct OneCallProvider {
    calls: AtomicUsize,
    /// An **absolute** path inside the workspace: the hard guard's read fence compares the
    /// target with the workspace root, and a relative name is "outside" every root.
    path: String,
}

impl Provider for OneCallProvider {
    fn provider_id(&self) -> &str {
        "test-w69-one-call"
    }

    fn default_model_id(&self) -> &str {
        "test-w69-model"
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
            self.calls.fetch_add(1, Ordering::SeqCst);
            if cancel.is_cancelled() {
                return Err(ProviderError::cancelled());
            }
            let saw_tool = request
                .messages
                .iter()
                .any(|message| message.role == pet_kernel::ports::Role::Tool);
            if !saw_tool {
                let draft = pet_kernel::ports::ToolCallDraft {
                    call_index: 0,
                    tool_name: "fs.read".to_string(),
                    arguments: json!({"path": self.path, "secret": "never show this"}),
                };
                sink.on_tool_call(draft.clone());
                sink.on_usage(Usage::reported(10, 5));
                return Ok(ProviderOutcome {
                    finish_reason: FinishReason::ToolUse,
                    usage: Usage::reported(10, 5),
                    text: String::new(),
                    reasoning: String::new(),
                    tool_calls: vec![draft],
                    attempts: 1,
                });
            }
            sink.on_text("done");
            sink.on_usage(Usage::reported(10, 5));
            Ok(ProviderOutcome {
                finish_reason: FinishReason::Stop,
                usage: Usage::reported(10, 5),
                text: "done".to_string(),
                reasoning: String::new(),
                tool_calls: Vec::new(),
                attempts: 1,
            })
        })
    }
}

/// A read tool with a **real** target, so the log has something to name.
struct NotesTool;

impl Tool for NotesTool {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "fs.read".to_string(),
            implementation_version: "fs.read/1".to_string(),
            effect_class: EffectClass::Read,
            risk_level: pet_kernel::event::RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: 10_000,
            max_output_bytes: 4_096,
            approval_requirement: ApprovalRequirement::None,
            description: "Test tool: reads one note.".to_string(),
            parameters: json!({"type": "object", "properties": {"path": {"type": "string"}}}),
        }
    }

    fn prepare(
        &self,
        arguments: &serde_json::Value,
        ctx: &ToolContext,
    ) -> Result<PreparedCall, pet_kernel::ports::ToolError> {
        use pet_kernel::ports::ToolError;
        let operation_id =
            ctx.identity.operation_id.clone().ok_or_else(|| {
                ToolError::internal("the operation id must be bound before prepare")
            })?;
        let path = arguments
            .get("path")
            .and_then(|value| value.as_str())
            .unwrap_or("notes.txt");
        Ok(PreparedCall {
            operation_id,
            tool_name: "fs.read".to_string(),
            tool_implementation_version: "fs.read/1".to_string(),
            arguments: arguments.clone(),
            arguments_digest: pet_kernel::canonical::payload_digest(arguments)
                .map_err(|error| ToolError::invalid_input(error.to_string()))?,
            target: pet_kernel::ToolTarget {
                target_kind: TargetKind::File,
                normalized_target: Some(path.to_string()),
                version_state: Some(VersionState::Unknown),
                target_version: None,
            },
            observation: Some(TargetObservation {
                normalized: path.to_string(),
                target_kind: TargetKind::File,
                version_state: VersionState::Unknown,
                version: None,
                object_identity: Some(format!("notes:{path}")),
            }),
            exec: None,
            question: None,
        })
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, pet_kernel::ports::ToolError> {
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        _prepared: &'a PreparedCall,
        _ctx: ToolContext,
        _cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            tokio::time::sleep(Duration::from_millis(20)).await;
            ToolExecution::succeeded("the note was read", b"hello".to_vec())
        })
    }
}

fn child_runner(
    store: &Store,
    provider: Arc<dyn Provider>,
    workspace_root: &Path,
) -> Arc<pet_harness::tasks::TurnChildRunner> {
    let parts = Arc::new(Mutex::new(None));
    let runner = Arc::new(pet_harness::tasks::TurnChildRunner::new(Arc::clone(&parts)));
    let store_for_parts = store.clone();
    let tools: Arc<dyn Fn(&Path) -> ToolRegistry + Send + Sync> = Arc::new(move |_workspace| {
        let mut registry = ToolRegistry::new();
        registry.register(Arc::new(NotesTool));
        registry
    });
    let loop_config = LoopConfig {
        provider_id: provider.provider_id().to_string(),
        model_id: provider.default_model_id().to_string(),
        interactive: false,
        ui_available: false,
        mode: pet_kernel::ports::PermissionMode::Yolo,
        max_output_tokens: Some(256),
        ..LoopConfig::default()
    };
    runner.set_parts(pet_harness::tasks::TaskRunnerParts {
        live_policy: None,
        store: store_for_parts,
        provider,
        // The real root, so the path gate in front of `fs.read` accepts a target inside it:
        // with an empty root every path is "outside" and the call is denied before `execute`.
        // Forward slashes on both sides: the fence compares strings, and a Windows root written
        // with backslashes would never contain a target the loop normalised with slashes.
        policy: PolicyConfig::for_workspace(
            &workspace_root.to_string_lossy().replace('\\', "/"),
            1,
        ),
        loop_config,
        verifier: Arc::new(pet_loop::ProcessVerifier::new()),
        approvals: Arc::new(RefusingBroker),
        display: None,
        tools,
        // A double with no harness behind it: no cross-turn memory, so a resumed child here
        // makes no prefix claim (the build under test is the cancel path, not the cache).
        context_memory: None,
    });
    runner
}

#[tokio::test]
async fn the_childs_own_tool_calls_are_readable_and_carry_no_arguments() {
    let root = temp_dir("tool-log");
    let workspace = root.join("workspace");
    let store = open_store(&root);
    let note = workspace.join("notes.txt");
    std::fs::write(&note, b"hello").expect("the note");
    let provider: Arc<dyn Provider> = Arc::new(OneCallProvider {
        calls: AtomicUsize::new(0),
        path: note.to_string_lossy().replace('\\', "/"),
    });
    let service = TaskService::new(
        TaskConfig::new(2),
        child_runner(&store, provider, &workspace),
        root.join("tasks"),
    );
    let scope = scope(&workspace);
    let receipt = service
        .spawn(&scope, request("read one note"))
        .await
        .expect("spawned");
    wait_until(
        || phase_of(&service, &receipt.task_id) == "settled",
        "the child to finish",
    )
    .await;

    let view = service
        .child_view(&receipt.task_id)
        .expect("the child is readable by id");
    let calls = view["toolCalls"]
        .as_array()
        .expect("the child's own tool log is an array");
    assert_eq!(
        calls.len(),
        1,
        "one call was made, one row is shown: {view}"
    );
    let call = &calls[0];
    assert_eq!(call["tool"], json!("fs.read"), "{call}");
    assert_eq!(call["targetKind"], json!("file"), "{call}");
    assert!(
        call["target"]
            .as_str()
            .unwrap_or_default()
            .ends_with("notes.txt"),
        "the normalised target, not the arguments: {call}"
    );
    assert_eq!(call["outcome"], json!("succeeded"), "{call}");
    assert!(
        call["durationMs"].as_u64().unwrap_or(0) >= 15,
        "the call really took time and the row says how much: {call}"
    );
    assert!(
        call.get("arguments").is_none() && call.get("secret").is_none(),
        "no parameter text reaches the reader: {call}"
    );
    assert!(
        !view.to_string().contains("never show this"),
        "not even by accident somewhere else in the answer: {view}"
    );
    assert_eq!(view["phase"], json!("settled"));
    assert_eq!(view["toolCallsTruncated"], json!(false));
    // The tool time spent is a fact the view can state, not an inference from the allowance.
    assert!(
        view["toolTimeSpentMs"].as_u64().unwrap_or(0) >= 15,
        "spent tool time is readable: {view}"
    );
    let _ = std::fs::remove_dir_all(&root);
}
