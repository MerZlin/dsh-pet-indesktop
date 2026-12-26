//! W16-D6: restricted parent–child subtask parallelism (design §9.2-a, §16.3).
//!
//! This file is the machine gate for the batch. It is written so that each of the six demands in
//! the lane's brief has a test that fails when the rule is broken, not when a number is different:
//!
//! * **Real overlap, proved by a barrier.** Two children each call `sync.gate`, which only lets go
//!   when a *second* child is inside it at the same time. `taskCount == 2` is not evidence of
//!   anything; the gate is. The same test runs the identical pair with `maxChildren = 1` and the
//!   gate must **not** trip — that is what makes the barrier a detector rather than a decoration.
//! * **One level.** A child's own table has no `task.*`, and the service refuses depth ≥ 1.
//! * **A conflict never overwrites.** Real files on disk: two isolated children write different
//!   content to the same path, the parent's file is read back byte-for-byte unchanged, and both
//!   candidates are offered.
//! * **Cancel means quiet.** Stop dispatch → cancel tokens → end registered processes (a real OS
//!   process that would otherwise outlive the test) → drain → only then `quiescent`.
//! * **One budget pool.** Two children on a three-request pool cannot each spend three; the total
//!   never exceeds the pool, and an unused reservation comes back.
//! * **A restart does not re-run.** A durable `running` row from a previous process becomes
//!   `unknown`, and the runner is never called.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_harness::tasks::{
    apply_merge, plan_merge, AuditKind, BudgetPool, ChangedPath, ChildMergeInput, ChildRunContext,
    ChildRunOutcome, ChildRunner, ConflictKind, ParentChanges, ParentFinish, ParentPhase,
    ParentScope, RegisteredProcess, ResultKind, SpawnRequest, TaskConfig, TaskRunnerParts,
    TaskService, TurnChildRunner, VerificationState, WorkspaceMode, SUBTASK_CANCEL_DRAIN,
};
use pet_kernel::event::{EffectClass, TargetKind, VersionState};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, FinishReason, ModelCapabilities, ModelLimits, PreparedCall,
    Provider, ProviderError, ProviderOutcome, ProviderRequest, ProviderSink, RecheckOutcome,
    TargetObservation, Tool, ToolContext, ToolDescriptor, ToolError, ToolExecution, ToolRegistry,
    Usage,
};
use pet_kernel::{CancelToken, Identity};
use pet_loop::{LoopConfig, RefusingBroker};
use pet_permission::PolicyConfig;
use pet_rpc::Backend;
use pet_store::{Store, StoreOptions, TaskChildRow, TaskResultRow};

// ---------------------------------------------------------------------------
// helpers
// ---------------------------------------------------------------------------

fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-w16-d6-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(dir.join("workspace")).expect("workspace");
    dir
}

fn open_store(root: &Path, label: &str) -> Store {
    Store::open(StoreOptions::new(
        root.join(format!("store-{label}")),
        "profile:test",
        "instance:d6",
        1,
    ))
    .expect("store opens")
}

const LIMITS: ModelLimits = ModelLimits {
    context_window: 131_072,
    max_output_tokens: 8_192,
};

/// A tool whose only job is to tell the truth about concurrency: it records how many children
/// were inside it at once, and it refuses to look like a pass when only one ever arrived.
struct SyncGate {
    live: AtomicUsize,
    peak: AtomicUsize,
    arrivals: AtomicUsize,
    /// How long one arrival waits for a second before giving up.
    patience: Duration,
}

impl SyncGate {
    fn new(patience_ms: u64) -> Arc<SyncGate> {
        Arc::new(SyncGate {
            live: AtomicUsize::new(0),
            peak: AtomicUsize::new(0),
            arrivals: AtomicUsize::new(0),
            patience: Duration::from_millis(patience_ms),
        })
    }

    fn peak(&self) -> usize {
        self.peak.load(Ordering::SeqCst)
    }

    fn arrivals(&self) -> usize {
        self.arrivals.load(Ordering::SeqCst)
    }
}

impl Tool for SyncGate {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "sync.gate".to_string(),
            implementation_version: "sync.gate/1".to_string(),
            effect_class: EffectClass::Read,
            risk_level: pet_kernel::event::RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: 10_000,
            max_output_bytes: 4_096,
            approval_requirement: ApprovalRequirement::None,
            description: "Test barrier: records how many callers overlapped inside it.".to_string(),
            parameters: json!({"type": "object", "properties": {}}),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let operation_id =
            ctx.identity.operation_id.clone().ok_or_else(|| {
                ToolError::internal("the operation id must be bound before prepare")
            })?;
        let observation = TargetObservation {
            normalized: "sync.gate".to_string(),
            target_kind: TargetKind::Unknown,
            version_state: VersionState::Unknown,
            version: None,
            object_identity: Some(format!("sync.gate:{}", ctx.identity.session_id)),
        };
        Ok(PreparedCall {
            operation_id,
            tool_name: "sync.gate".to_string(),
            tool_implementation_version: "sync.gate/1".to_string(),
            arguments: arguments.clone(),
            arguments_digest: pet_kernel::canonical::payload_digest(arguments)
                .map_err(|error| ToolError::invalid_input(error.to_string()))?,
            target: pet_kernel::ToolTarget {
                target_kind: TargetKind::Unknown,
                normalized_target: Some("sync.gate".to_string()),
                version_state: Some(VersionState::Unknown),
                target_version: None,
            },
            observation: Some(observation),
            exec: None,
            question: None,
        })
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        _prepared: &'a PreparedCall,
        _ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            let live = self.live.fetch_add(1, Ordering::SeqCst) + 1;
            self.peak.fetch_max(live, Ordering::SeqCst);
            self.arrivals.fetch_add(1, Ordering::SeqCst);
            let deadline = Instant::now() + self.patience;
            while Instant::now() < deadline {
                if self.peak() >= 2 || cancel.is_cancelled() {
                    break;
                }
                tokio::time::sleep(Duration::from_millis(5)).await;
            }
            self.live.fetch_sub(1, Ordering::SeqCst);
            let peak = self.peak();
            let body = serde_json::to_vec(&json!({
                "peak": peak,
                "arrivals": self.arrivals(),
                "overlapped": peak >= 2,
                "cancelled": cancel.is_cancelled(),
            }))
            .unwrap_or_default();
            let mut execution = ToolExecution::succeeded(
                format!("gate: peak {peak} caller(s) inside at once"),
                body,
            );
            execution.side_effect_started = false;
            execution
        })
    }
}

/// The provider a child turn talks to. One tool round (`sync.gate`), then an answer that carries
/// the gate's own JSON — so the child's summary *is* the concurrency evidence, and a child that
/// never reached the gate says something the test can tell apart.
struct GateProvider {
    calls: AtomicUsize,
}

impl GateProvider {
    fn new() -> Arc<GateProvider> {
        Arc::new(GateProvider {
            calls: AtomicUsize::new(0),
        })
    }
}

impl Provider for GateProvider {
    fn provider_id(&self) -> &str {
        "test-w16-gate"
    }

    fn default_model_id(&self) -> &str {
        "test-w16-model"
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
            let saw_tool_result = request
                .messages
                .iter()
                .any(|message| message.role == pet_kernel::ports::Role::Tool);
            if !saw_tool_result {
                sink.on_tool_call(pet_kernel::ports::ToolCallDraft {
                    call_index: 0,
                    tool_name: "sync.gate".to_string(),
                    arguments: json!({}),
                });
                sink.on_usage(Usage::reported(10, 5));
                return Ok(ProviderOutcome {
                    finish_reason: FinishReason::ToolUse,
                    usage: Usage::reported(10, 5),
                    text: String::new(),
                    reasoning: String::new(),
                    tool_calls: vec![pet_kernel::ports::ToolCallDraft {
                        call_index: 0,
                        tool_name: "sync.gate".to_string(),
                        arguments: json!({}),
                    }],
                    attempts: 1,
                });
            }
            let gate = request
                .messages
                .iter()
                .rev()
                .find(|message| message.role == pet_kernel::ports::Role::Tool)
                .map(|message| message.text.clone())
                .unwrap_or_default();
            let answer = format!("gate reported {gate}");
            sink.on_text(&answer);
            sink.on_usage(Usage::reported(10, 5));
            Ok(ProviderOutcome {
                finish_reason: FinishReason::Stop,
                usage: Usage::reported(10, 5),
                text: answer,
                reasoning: String::new(),
                tool_calls: Vec::new(),
                attempts: 1,
            })
        })
    }
}

/// A child runner that starts a **real** operating-system process, registers it, and then waits
/// for its cancel token. Used to prove that cancellation ends registered processes before the
/// service claims quiescence — with a process that really would outlive the test otherwise.
struct ProcessChildRunner {
    root: PathBuf,
    spawned: AtomicUsize,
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

impl ProcessChildRunner {
    fn new(root: &Path) -> Arc<ProcessChildRunner> {
        Arc::new(ProcessChildRunner {
            root: root.to_path_buf(),
            spawned: AtomicUsize::new(0),
        })
    }
}

impl ChildRunner for ProcessChildRunner {
    fn run(&self, ctx: ChildRunContext, cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async move {
            self.spawned.fetch_add(1, Ordering::SeqCst);
            let log = self
                .root
                .join(format!("{}.pid.log", ctx.task_id.replace(':', "_")));
            let mut command = if cfg!(windows) {
                let mut command = std::process::Command::new("cmd");
                command.args(["/c", "ping", "-n", "60", "127.0.0.1"]);
                command
            } else {
                let mut command = std::process::Command::new("sleep");
                command.arg("60");
                command
            };
            let child = match command
                .stdout(std::process::Stdio::null())
                .stderr(std::process::Stdio::null())
                .spawn()
            {
                Ok(child) => child,
                Err(error) => {
                    return ChildRunOutcome::failed(format!("could not start the probe: {error}"))
                }
            };
            let pid = child.id();
            let _ = std::fs::write(&log, format!("{pid}\n"));
            ctx.processes.register(
                ctx.task_id.clone(),
                Arc::new(ChildProcess {
                    child: Mutex::new(child),
                    command: format!("probe {pid}"),
                }),
            );
            // Wait for the cancel, exactly like a long tool call would.
            while !cancel.is_cancelled() {
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
            ChildRunOutcome::cancelled("cancelled while the probe process was running")
        })
    }
}

fn child_runner_parts(
    store: &Store,
    provider: Arc<dyn Provider>,
    gate: Arc<SyncGate>,
) -> (Arc<TurnChildRunner>, Arc<Mutex<Option<TaskRunnerParts>>>) {
    let parts = Arc::new(Mutex::new(None));
    let runner = Arc::new(TurnChildRunner::new(Arc::clone(&parts)));
    let store_for_parts = store.clone();
    let tools: Arc<dyn Fn(&Path) -> ToolRegistry + Send + Sync> =
        Arc::new(move |workspace: &Path| {
            // The child's table: the gate plus the real file tools, and deliberately **no** `task.*`
            // — depth one is structural, not a promise.
            let mut registry = ToolRegistry::new();
            registry
                .register(gate.clone())
                .register(Arc::new(pet_tools::FsWrite))
                .register(Arc::new(pet_tools::FsRead::default()));
            let _ = workspace;
            registry
        });
    let mut loop_config = LoopConfig {
        provider_id: provider.provider_id().to_string(),
        model_id: provider.default_model_id().to_string(),
        interactive: false,
        ui_available: false,
        mode: pet_kernel::ports::PermissionMode::Yolo,
        max_output_tokens: Some(256),
        ..LoopConfig::default()
    };
    // The child inherits the parent's mode. This fixture models an unattended parent the operator
    // has already approved (`--approval allow`), which is the same sentence `ApprovalPolicy::Allow`
    // expresses one layer up; a NonInteractive parent's asks are denied for the child too, and that
    // inheritance is the design, not a workaround.
    loop_config.budget.max_model_requests = Some(8);
    loop_config.budget.max_wall_clock_ms = 60_000;
    loop_config.wall_clock_explicit = true;
    runner.set_parts(TaskRunnerParts {
        live_policy: None,
        store: store_for_parts,
        provider,
        policy: PolicyConfig::for_workspace("", 1),
        loop_config,
        verifier: Arc::new(pet_loop::ProcessVerifier::new()),
        approvals: Arc::new(RefusingBroker),
        display: None,
        tools,
        context_memory: None,
        request_observer: None,
    });
    (runner, parts)
}

fn scope(turn: &str, session: &str, workspace: &Path, pool: u64) -> ParentScope {
    ParentScope::turn(turn, session, workspace, pool)
}

async fn wait_until(mut condition: impl FnMut() -> bool, label: &str) {
    let deadline = Instant::now() + Duration::from_secs(20);
    while Instant::now() < deadline {
        if condition() {
            return;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    panic!("timed out waiting for {label}");
}

fn gate_of(summary: &str) -> Value {
    let start = summary.find('{').unwrap_or(0);
    let end = summary.rfind('}').map(|at| at + 1).unwrap_or(summary.len());
    serde_json::from_str(&summary[start..end]).unwrap_or_else(|error| {
        panic!("the child's summary carried no gate JSON ({error}): {summary}")
    })
}

// ---------------------------------------------------------------------------
// ① the barrier: two children really run at once, and the gate proves it
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn the_barrier_proves_two_children_run_at_the_same_time() {
    let root = temp_dir("barrier-parallel");
    let workspace = root.join("workspace");
    let store = open_store(&root, "parallel");
    let gate = SyncGate::new(1_500);
    let provider = GateProvider::new();
    let (runner, _parts) = child_runner_parts(&store, provider, Arc::clone(&gate));
    let service = TaskService::new(TaskConfig::new(2), runner, root.join("tasks"));
    let parent = scope("turn:p1", "session:parent", &workspace, 16);

    for instruction in ["count the fixtures", "list the headers"] {
        service
            .spawn(
                &parent,
                SpawnRequest {
                    task: instruction.to_string(),
                    workspace_mode: WorkspaceMode::ReadOnly,
                    allowed_paths: Vec::new(),
                    budget: pet_harness::tasks::TaskBudget::requests(4),
                    deadline_ms: None,
                    role_id: None,
                    detach: false,
                    origin: Default::default(),
                },
            )
            .await
            .expect("the first two children are within the limit");
    }
    wait_until(
        || {
            service
                .list("turn:p1")
                .iter()
                .filter(|child| child.phase.is_terminal())
                .count()
                == 2
        },
        "both children to settle",
    )
    .await;

    assert!(
        gate.peak() >= 2,
        "two children had to be inside the barrier at the same time, peak was {}",
        gate.peak()
    );
    for child in service.list("turn:p1") {
        let result = child.result.expect("every child has a result");
        assert_eq!(result.kind, ResultKind::Committed, "{result:?}");
        let gate = gate_of(&result.summary);
        assert_eq!(
            gate["overlapped"],
            json!(true),
            "the child's own gate report has to show the overlap: {}",
            result.summary
        );
    }
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn one_child_at_a_time_can_not_trip_the_barrier() {
    let root = temp_dir("barrier-serial");
    let workspace = root.join("workspace");
    let store = open_store(&root, "serial");
    // Short patience: with a limit of one, the first child must give up on its own.
    let gate = SyncGate::new(250);
    let provider = GateProvider::new();
    let (runner, _parts) = child_runner_parts(&store, provider, Arc::clone(&gate));
    let service = TaskService::new(TaskConfig::new(1), runner, root.join("tasks"));
    let parent = scope("turn:s1", "session:parent", &workspace, 16);

    service
        .spawn(
            &parent,
            SpawnRequest {
                task: "first".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: pet_harness::tasks::TaskBudget::requests(3),
                deadline_ms: None,
                role_id: None,
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("the first child is within the limit");
    let refused = service
        .spawn(
            &parent,
            SpawnRequest {
                task: "second".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: pet_harness::tasks::TaskBudget::requests(3),
                deadline_ms: None,
                role_id: None,
                detach: false,
                origin: Default::default(),
            },
        )
        .await;
    // F3 Task 2: the second child is **queued** — the barrier this test is about (one child at
    // a time actually running) still holds, but it holds by admission, not by refusal.
    let queued = refused.expect("a second child is queued, not refused");
    assert_eq!(
        queued.status, "queued",
        "one at a time still means one *running*"
    );

    wait_until(
        || {
            service
                .list("turn:s1")
                .iter()
                .all(|child| child.phase.is_terminal())
        },
        "the single child to settle",
    )
    .await;
    assert_eq!(
        gate.peak(),
        1,
        "with one child at a time the barrier must never see two callers"
    );
    let result = service.list("turn:s1")[0].result.clone().expect("result");
    assert_eq!(gate_of(&result.summary)["overlapped"], json!(false));
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// ② fan-out limits and the single level
// ---------------------------------------------------------------------------

#[test]
fn the_default_is_two_children_and_the_user_setting_stops_at_four() {
    assert_eq!(TaskConfig::default_for().max_children(), 2);
    assert_eq!(TaskConfig::new(3).max_children(), 3);
    assert_eq!(
        TaskConfig::new(9).max_children(),
        4,
        "clamped to the ceiling"
    );
    assert_eq!(TaskConfig::new(0).max_children(), 0);
    assert!(TaskConfig::new(0).is_off(), "0 is the off switch");
    assert!(!TaskConfig::default_for().is_off());
    assert_eq!(
        TaskConfig::default_for().cancel_drain_idle(),
        SUBTASK_CANCEL_DRAIN,
        "the cancel-drain default is 20 s of idle; tests/later calls may override it"
    );
    assert_eq!(
        TaskConfig::new(2)
            .with_cancel_drain_idle_ms(75)
            .cancel_drain_idle(),
        Duration::from_millis(75)
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_child_can_not_spawn_another_child() {
    let root = temp_dir("depth");
    let workspace = root.join("workspace");
    let store = open_store(&root, "depth");
    let gate = SyncGate::new(10);
    let provider = GateProvider::new();
    let (runner, parts) = child_runner_parts(&store, provider, Arc::clone(&gate));
    let service = TaskService::new(TaskConfig::new(2), runner, root.join("tasks"));
    let parent = scope("turn:d1", "session:parent", &workspace, 8);

    // The service refuses a grandchild, and it says which level it is refusing.
    let child_scope = parent.as_child("session:parent::task::one");
    let refused = service
        .spawn(
            &child_scope,
            SpawnRequest {
                task: "grandchild".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: pet_harness::tasks::TaskBudget::requests(2),
                deadline_ms: None,
                role_id: None,
                detach: false,
                origin: Default::default(),
            },
        )
        .await;
    match refused {
        Err(error) => assert!(
            error.to_string().contains("one level deep"),
            "the refusal has to name the rule: {error}"
        ),
        Ok(receipt) => panic!("a child spawned a child: {receipt:?}"),
    }

    // And the child's own tool table has no `task.*` in it: the second, structural reason.
    let parts = parts
        .lock()
        .expect("parts")
        .clone()
        .expect("parts installed");
    let table = (parts.tools)(&workspace);
    assert!(
        table.names().iter().all(|name| !name.starts_with("task.")),
        "a child's table must not offer task tools: {:?}",
        table.names()
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// "Sharing the tree is safe" has to be a property of the table, not a sentence in the prompt: a
/// `read_only` child is offered no writer at all, and an `isolated_write` child keeps them (it
/// writes in its own copy, and the parent merges).
#[test]
fn a_read_only_child_is_offered_no_writer_at_all() {
    let root = temp_dir("read-only-table");
    let workspace = root.join("workspace");
    let factory: Arc<dyn Fn(&Path) -> ToolRegistry + Send + Sync> = Arc::new(|workspace: &Path| {
        pet_tools::registry_with_host(
            workspace,
            pet_tools::HostWiring {
                // Subtasks off for the child's own table: this is the depth-one rule in the
                // same fixture (the parent's table is what offers `task.*`).
                tasks: None,
                ..Default::default()
            },
        )
    });
    let shared =
        pet_harness::tasks::child_tool_table(&factory, &workspace, WorkspaceMode::ReadOnly);
    for withheld in pet_harness::tasks::READ_ONLY_WITHHELD
        .iter()
        .copied()
        .chain(["exec.start", "exec.stop"])
    {
        assert!(
            !shared.names().iter().any(|name| name == withheld),
            "{withheld} must not be offered to a read-only child: {:?}",
            shared.names()
        );
    }
    for kept in ["fs.read", "fs.list", "fs.search", "fs.glob", "exec.list"] {
        assert!(
            shared.names().iter().any(|name| name == kept),
            "{kept} is a reader and has to stay: {:?}",
            shared.names()
        );
    }

    // The isolated child keeps the writers: its workspace is its own copy.
    let isolated =
        pet_harness::tasks::child_tool_table(&factory, &workspace, WorkspaceMode::IsolatedWrite);
    for writer in ["fs.write", "fs.edit", "exec.run"] {
        assert!(
            isolated.names().iter().any(|name| name == writer),
            "{writer} has to be available in an isolated copy: {:?}",
            isolated.names()
        );
    }
    // Idempotent, so a caller cannot strip the same table into something different by accident.
    let twice = pet_harness::tasks::read_only_table(pet_harness::tasks::read_only_table(shared));
    assert_eq!(
        twice.names().len(),
        pet_harness::tasks::child_tool_table(&factory, &workspace, WorkspaceMode::ReadOnly)
            .names()
            .len()
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// ③ merge: five cases, and a conflict never overwrites
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn divergent_writes_are_a_conflict_and_the_live_file_is_untouched() {
    let root = temp_dir("merge-conflict");
    let workspace = root.join("workspace");
    let live = workspace.join("notes.md");
    std::fs::write(&live, "the user's version\n").expect("seed");
    let before = std::fs::read(&live).expect("read back");

    let a_root = root.join("a");
    let b_root = root.join("b");
    std::fs::create_dir_all(&a_root).expect("dir");
    std::fs::create_dir_all(&b_root).expect("dir");
    std::fs::write(a_root.join("notes.md"), "child A\n").expect("a");
    std::fs::write(b_root.join("notes.md"), "child B\n").expect("b");

    let children = vec![
        ChildMergeInput {
            task_id: "task:a".to_string(),
            result_ref: "task-result://task:a/1".to_string(),
            base_digest: "base".to_string(),
            changed: vec![ChangedPath::modified("notes.md", "base-sha", "sha-a")],
            kind: ResultKind::Committed,
            verification_state: VerificationState::Unverified,
        },
        ChildMergeInput {
            task_id: "task:b".to_string(),
            result_ref: "task-result://task:b/1".to_string(),
            base_digest: "base".to_string(),
            changed: vec![ChangedPath::modified("notes.md", "base-sha", "sha-b")],
            kind: ResultKind::Committed,
            verification_state: VerificationState::Unverified,
        },
    ];
    let plan = plan_merge(
        &children,
        &ParentChanges {
            base_digest: "base".to_string(),
            changed: Vec::new(),
        },
    );
    assert_eq!(plan.result_kind(), ResultKind::Conflict);
    let conflict = plan.conflicts()[0];
    assert_eq!(conflict.candidates.len(), 2, "both candidates are offered");

    let mut roots = BTreeMap::new();
    roots.insert("task:a".to_string(), a_root);
    roots.insert("task:b".to_string(), b_root);
    let applied = apply_merge(&plan, &workspace, &roots);
    assert!(applied.written.is_empty(), "{applied:?}");
    assert_eq!(applied.skipped_conflicts, vec!["notes.md".to_string()]);
    assert_eq!(
        std::fs::read(&live).expect("read back"),
        before,
        "a conflict must not touch the live file: last-write-wins is exactly what this refuses"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_single_childs_change_is_applied_and_names_its_source() {
    let root = temp_dir("merge-apply");
    let workspace = root.join("workspace");
    let a_root = root.join("a");
    std::fs::create_dir_all(a_root.join("sub")).expect("dir");
    std::fs::write(a_root.join("sub/out.txt"), "from the child\n").expect("write");

    let children = vec![ChildMergeInput {
        task_id: "task:a".to_string(),
        result_ref: "task-result://task:a/1".to_string(),
        base_digest: "base".to_string(),
        changed: vec![ChangedPath::added("sub/out.txt", "sha")],
        kind: ResultKind::Committed,
        verification_state: VerificationState::Unverified,
    }];
    let plan = plan_merge(
        &children,
        &ParentChanges {
            base_digest: "base".to_string(),
            changed: Vec::new(),
        },
    );
    let mut roots = BTreeMap::new();
    roots.insert("task:a".to_string(), a_root);
    let applied = apply_merge(&plan, &workspace, &roots);
    assert_eq!(applied.written, vec!["sub/out.txt".to_string()]);
    assert_eq!(
        std::fs::read_to_string(workspace.join("sub/out.txt")).expect("merged file"),
        "from the child\n"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_parent_change_since_the_base_keeps_the_parents_version() {
    let root = temp_dir("merge-stale");
    let workspace = root.join("workspace");
    let live = workspace.join("a.txt");
    std::fs::write(
        &live,
        "the parent's own edit
",
    )
    .expect("seed");
    let before = std::fs::read(&live).expect("read back");
    let child_root = root.join("child");
    std::fs::create_dir_all(&child_root).expect("dir");
    std::fs::write(
        child_root.join("a.txt"),
        "the child's version
",
    )
    .expect("write");

    let children = vec![ChildMergeInput {
        task_id: "task:a".to_string(),
        result_ref: "task-result://task:a/1".to_string(),
        base_digest: "base".to_string(),
        changed: vec![ChangedPath::modified("a.txt", "base-sha", "child-sha")],
        kind: ResultKind::Committed,
        verification_state: VerificationState::Unverified,
    }];
    let plan = plan_merge(
        &children,
        &ParentChanges {
            base_digest: "base".to_string(),
            changed: vec![ChangedPath::modified("a.txt", "base-sha", "parent-sha")],
        },
    );
    assert_eq!(plan.conflicts()[0].kind, ConflictKind::StaleBase);
    let mut roots = BTreeMap::new();
    roots.insert("task:a".to_string(), child_root);
    let applied = apply_merge(&plan, &workspace, &roots);
    assert!(applied.written.is_empty(), "{applied:?}");
    assert_eq!(
        std::fs::read(&live).expect("read back"),
        before,
        "the parent moved this path, so the child's stale base cannot overwrite it"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_delete_next_to_a_modify_is_a_conflict() {
    let root = temp_dir("merge-delete");
    let workspace = root.join("workspace");
    let live = workspace.join("a.txt");
    std::fs::write(
        &live, "shared
",
    )
    .expect("seed");
    let a_root = root.join("a");
    let b_root = root.join("b");
    std::fs::create_dir_all(&a_root).expect("dir");
    std::fs::create_dir_all(&b_root).expect("dir");
    std::fs::write(
        b_root.join("a.txt"),
        "child B changed it
",
    )
    .expect("write");

    let children = vec![
        ChildMergeInput {
            task_id: "task:a".to_string(),
            result_ref: "task-result://task:a/1".to_string(),
            base_digest: "base".to_string(),
            changed: vec![ChangedPath::deleted("a.txt", "base-sha")],
            kind: ResultKind::Committed,
            verification_state: VerificationState::Unverified,
        },
        ChildMergeInput {
            task_id: "task:b".to_string(),
            result_ref: "task-result://task:b/1".to_string(),
            base_digest: "base".to_string(),
            changed: vec![ChangedPath::modified("a.txt", "base-sha", "b-sha")],
            kind: ResultKind::Committed,
            verification_state: VerificationState::Unverified,
        },
    ];
    let plan = plan_merge(
        &children,
        &ParentChanges {
            base_digest: "base".to_string(),
            changed: Vec::new(),
        },
    );
    assert_eq!(plan.conflicts()[0].kind, ConflictKind::DeleteVsModify);
    let mut roots = BTreeMap::new();
    roots.insert("task:a".to_string(), a_root);
    roots.insert("task:b".to_string(), b_root);
    let applied = apply_merge(&plan, &workspace, &roots);
    assert!(
        applied.deleted.is_empty() && applied.written.is_empty(),
        "{applied:?}"
    );
    assert!(live.is_file(), "nothing was deleted on a conflict");
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// ④ budget: one pool, no child can bypass it
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn two_children_can_not_each_spend_the_whole_pool() {
    let root = temp_dir("budget");
    let workspace = root.join("workspace");
    let store = open_store(&root, "budget");
    let gate = SyncGate::new(20);
    let provider = GateProvider::new();
    let (runner, _parts) = child_runner_parts(
        &store,
        Arc::clone(&provider) as Arc<dyn Provider>,
        Arc::clone(&gate),
    );
    // A pool of three: each child needs two requests (one tool round, one answer), so together
    // they would want four. The pool is the ceiling, not the sum of the children's asks.
    let service = TaskService::new(TaskConfig::new(2), runner, root.join("tasks"));
    let parent = scope("turn:b1", "session:parent", &workspace, 3);

    for instruction in ["first", "second"] {
        let receipt = service
            .spawn(
                &parent,
                SpawnRequest {
                    task: instruction.to_string(),
                    workspace_mode: WorkspaceMode::ReadOnly,
                    allowed_paths: Vec::new(),
                    budget: pet_harness::tasks::TaskBudget::requests(2),
                    deadline_ms: None,
                    role_id: None,
                    detach: false,
                    origin: Default::default(),
                },
            )
            .await;
        assert!(
            receipt.is_ok(),
            "the pool has room for both reservations: {receipt:?}"
        );
    }
    wait_until(
        || {
            service
                .list("turn:b1")
                .iter()
                .all(|child| child.phase.is_terminal())
        },
        "both children to settle",
    )
    .await;

    let calls = provider.calls.load(Ordering::SeqCst) as u64;
    let ledger = service.ledger("turn:b1").expect("ledger");
    assert!(
        calls <= 3,
        "no more model requests may reach the endpoint than the pool allows, and {calls} did"
    );
    // The invariant a per-child ledger breaks: every request that really happened is on the one
    // ledger the parent can read. A child holding a private copy spends without the pool noticing.
    assert_eq!(
        ledger.spent, calls,
        "every request that happened has to be on the parent's ledger: {ledger:?}"
    );
    assert!(
        ledger.spent <= 3,
        "the pool is the ceiling, spent {} of {:?}: {ledger:?}",
        ledger.spent,
        ledger.limit
    );
    let total: u64 = ledger.spent_by_child.values().sum();
    assert_eq!(total, ledger.spent, "one ledger, not one per child");
    // One child completed; the other ran out and says so instead of quietly overrunning.
    let kinds: Vec<ResultKind> = service
        .list("turn:b1")
        .iter()
        .filter_map(|child| child.result.as_ref().map(|result| result.kind))
        .collect();
    assert!(
        kinds.contains(&ResultKind::Committed) && kinds.contains(&ResultKind::Failed),
        "expected one committed and one out-of-budget child, got {kinds:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn an_unused_reservation_goes_back_to_the_pool() {
    let mut pool = BudgetPool::new("turn:x", 6);
    assert_eq!(pool.reserve("task:a", 4).expect("granted"), 4);
    assert_eq!(
        pool.reserve("task:b", 4).expect("granted"),
        2,
        "only two were left"
    );
    pool.charge("task:a").expect("charged");
    assert_eq!(pool.refund("task:a"), 3, "three of the four came back");
    // `task:b` still holds its two, so the pool has 6 - 1 spent - 2 reserved = 3 to give.
    assert_eq!(pool.available(), Some(3), "the reservation came back");
    assert_eq!(pool.ledger().spent, 1);
}

#[test]
fn the_parent_and_its_children_spend_from_one_pool() {
    let mut pool = BudgetPool::new("turn:x", 2);
    pool.charge_parent().expect("the parent's own request");
    // One request is left, and a child asking for five is offered exactly that one.
    assert_eq!(pool.reserve("task:a", 5).expect("granted"), 1);
    assert!(
        pool.reserve("task:b", 1).is_err(),
        "nothing left to promise"
    );
    assert_eq!(pool.ledger().committed(), 2);
    assert_eq!(pool.ledger().parent_spent, Some(1));
}

#[test]
fn the_fold_detects_children_that_spent_more_than_the_pool() {
    use pet_harness::tasks::{fold, TaskEvent, TaskEventKind};
    let events = vec![
        TaskEvent::new(
            TaskEventKind::Spawned,
            "task:a",
            "turn:f",
            "session:p--a",
            0,
            4,
            None,
        ),
        TaskEvent::new(
            TaskEventKind::Spawned,
            "task:b",
            "turn:f",
            "session:p--b",
            0,
            4,
            None,
        ),
        TaskEvent::new(
            TaskEventKind::Result,
            "task:a",
            "turn:f",
            "session:p--a",
            1,
            4,
            None,
        ),
        TaskEvent::new(
            TaskEventKind::Result,
            "task:b",
            "turn:f",
            "session:p--b",
            1,
            4,
            None,
        ),
    ];
    let folded = fold(&events, ParentPhase::Running, 5);
    assert!(
        folded
            .audits()
            .iter()
            .any(|audit| audit.kind == AuditKind::Overspent),
        "eight requests against a pool of five has to be visible as an audit row: {:?}",
        folded.audits()
    );
}

// ---------------------------------------------------------------------------
// ⑤ cancellation: stop dispatch, end processes, drain, then report
// ---------------------------------------------------------------------------

/// A registered process that never stops on its own: `terminate` does nothing and `stopped` is
/// always false. This is what a machine looks like when a kill is requested and nobody proves it
/// landed — and the service must then refuse to call itself quiescent.
struct StubbornProcess;

impl RegisteredProcess for StubbornProcess {
    fn terminate(&self) -> bool {
        false
    }

    fn stopped(&self) -> bool {
        false
    }

    fn describe(&self) -> String {
        "stubborn probe".to_string()
    }
}

struct StubbornRunner;

impl ChildRunner for StubbornRunner {
    fn run(&self, ctx: ChildRunContext, cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async move {
            // The registry handed to a child is the service's own, so this is exactly what a real
            // child that started a process does.
            ctx.processes
                .register(ctx.task_id.clone(), Arc::new(StubbornProcess));
            while !cancel.is_cancelled() {
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
            ChildRunOutcome::cancelled("cancelled")
        })
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cancelling_the_parent_stops_dispatch_cancels_children_and_reports_quiet() {
    let root = temp_dir("cancel");
    let workspace = root.join("workspace");
    let runner = ProcessChildRunner::new(&root);
    let service = TaskService::new(TaskConfig::new(2), runner.clone(), root.join("tasks"));
    let parent = scope("turn:c1", "session:parent", &workspace, 12);

    for instruction in ["long one", "long two"] {
        service
            .spawn(
                &parent,
                SpawnRequest {
                    task: instruction.to_string(),
                    workspace_mode: WorkspaceMode::ReadOnly,
                    allowed_paths: Vec::new(),
                    budget: pet_harness::tasks::TaskBudget::requests(4),
                    deadline_ms: None,
                    role_id: None,
                    detach: false,
                    origin: Default::default(),
                },
            )
            .await
            .expect("spawned");
    }
    // Both children have to be *running* before the cancel, otherwise this would be a test about
    // a race in the test. The registered probe process is the evidence that the runner is inside.
    wait_until(
        || runner.spawned.load(Ordering::SeqCst) == 2 && service.processes().len() == 2,
        "both probe processes to start",
    )
    .await;

    let report = service.cancel_parent("turn:c1").await;
    assert!(report.dispatch_closed, "dispatch closes first: {report:?}");
    assert_eq!(report.cancel_requested, 2, "{report:?}");
    assert_eq!(
        report.settled, 2,
        "both children reached a terminal phase: {report:?}"
    );
    assert_eq!(
        report.results_drained, 2,
        "both results were drained: {report:?}"
    );
    assert!(
        report.processes_still_running.is_empty(),
        "the probe processes had to be ended: {report:?}"
    );
    assert!(report.quiescent, "nothing is running any more: {report:?}");
    // The reservations are back: each child refunded its own share when it settled, and the pool
    // that was promised to them is available again (nothing was actually spent — the probe runner
    // makes no model requests).
    let ledger = service.ledger("turn:c1").expect("ledger");
    assert!(
        ledger.reserved_by_child.is_empty(),
        "no reservation is left hanging: {ledger:?}"
    );
    assert_eq!(
        ledger.spent, 0,
        "the probe children spent nothing: {ledger:?}"
    );
    assert_eq!(
        ledger.available(),
        Some(12),
        "the whole pool is available again: {ledger:?}"
    );

    // No new dispatch after the cancellation.
    let refused = service
        .spawn(
            &parent,
            SpawnRequest {
                task: "after the cancel".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: pet_harness::tasks::TaskBudget::requests(1),
                deadline_ms: None,
                role_id: None,
                detach: false,
                origin: Default::default(),
            },
        )
        .await;
    assert!(
        refused.is_err(),
        "a cancelled parent cannot spawn: {refused:?}"
    );

    // Every child is terminal, and every result says it was cancelled.
    for child in service.list("turn:c1") {
        assert!(child.phase.is_terminal(), "{child:?}");
        let result = child.result.expect("a result");
        assert_eq!(result.kind, ResultKind::Cancelled, "{result:?}");
    }
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_process_that_will_not_die_makes_the_report_not_quiescent() {
    let root = temp_dir("cancel-stubborn");
    let workspace = root.join("workspace");
    let service = TaskService::new(
        TaskConfig::new(2),
        Arc::new(StubbornRunner),
        root.join("tasks"),
    );
    let parent = scope("turn:stub", "session:parent", &workspace, 8);
    service
        .spawn(
            &parent,
            SpawnRequest {
                task: "stubborn".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: pet_harness::tasks::TaskBudget::requests(2),
                deadline_ms: None,
                role_id: None,
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("spawned");
    wait_until(|| service.processes().len() == 1, "the probe to register").await;
    // The child's own token is cancelled by the parent's cancel; the process stays.
    let report = service.cancel_parent("turn:stub").await;
    assert!(
        !report.quiescent,
        "a registered process that cannot prove it stopped must block quiescence: {report:?}"
    );
    assert!(
        !report.processes_still_running.is_empty(),
        "and it has to be named: {report:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_parent_can_only_leave_children_running_with_the_users_yes() {
    let root = temp_dir("finish");
    let workspace = root.join("workspace");
    let runner = ProcessChildRunner::new(&root);
    let service = TaskService::new(TaskConfig::new(2), runner, root.join("tasks"));
    let parent = scope("turn:f1", "session:parent", &workspace, 8);
    service
        .spawn(
            &parent,
            SpawnRequest {
                task: "still going".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: pet_harness::tasks::TaskBudget::requests(2),
                deadline_ms: None,
                role_id: None,
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("spawned");

    wait_until(
        || service.processes().len() == 1,
        "the probe process to start",
    )
    .await;
    let refused = service
        .finish_parent(
            "turn:f1",
            ParentFinish::BackgroundGoal {
                authorized_by_user: false,
            },
        )
        .await;
    assert!(
        refused.is_err(),
        "running children may not become a background goal without the user: {refused:?}"
    );

    let report = service
        .finish_parent("turn:f1", ParentFinish::CancelRemaining)
        .await
        .expect("cancel is always allowed");
    assert_eq!(report.cancelled.len(), 1, "{report:?}");
    assert!(report.quiescent, "{report:?}");
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// ⑥ restart: an unsettled child becomes unknown and is not re-run
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_restart_marks_an_unsettled_child_unknown_and_never_reruns_it() {
    let root = temp_dir("restart");
    let store = open_store(&root, "restart");
    let now = pet_kernel::time::now_rfc3339_millis();
    store
        .task_record_spawn(TaskChildRow {
            task_id: "task:from-the-previous-process".to_string(),
            parent_turn_id: "turn:old".to_string(),
            parent_session_id: "session:parent".to_string(),
            child_session_id: "session:parent::task::old".to_string(),
            workspace_mode: "isolated_write".to_string(),
            allowed_paths: vec![],
            reserved_requests: 4,
            state: "running".to_string(),
            created_at: now.clone(),
            updated_at: now.clone(),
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
            wall_clock_ms: None,
            tool_time_ms: None,
            detached: false,
            origin: None,
        })
        .expect("the durable record");

    // A fresh process: the runner must not be asked to run anything.
    let runner = Arc::new(RecordingRunner::default());
    let service = TaskService::new(TaskConfig::new(2), runner.clone(), root.join("tasks"))
        .with_store(store.clone());
    let report = service.reconcile_after_restart();
    assert_eq!(
        report.unknown,
        vec!["task:from-the-previous-process".to_string()],
        "{report:?}"
    );
    assert!(report.rerun.is_empty(), "nothing is re-run: {report:?}");
    assert_eq!(
        runner.calls.load(Ordering::SeqCst),
        0,
        "the child runner was never entered"
    );

    let rows = store.task_children("turn:old").expect("rows");
    assert_eq!(
        rows[0].state, "unknown",
        "the row says what we know: {rows:?}"
    );
    let results = store.task_results("turn:old").expect("results");
    assert_eq!(results[0].kind, "unknown", "{results:?}");
    let _ = std::fs::remove_dir_all(&root);
}

/// A kill can land between the result write and the state write. The result is the stronger
/// fact: the restart must keep it and correct only the state, never replace a known outcome
/// with `unknown` (which the user would read as "we have no idea what happened").
#[tokio::test]
async fn a_restart_keeps_a_result_recorded_before_the_process_died() {
    let root = temp_dir("restart-recorded");
    let store = open_store(&root, "restart-recorded");
    let now = pet_kernel::time::now_rfc3339_millis();
    store
        .task_record_spawn(TaskChildRow {
            task_id: "task:recorded-then-killed".to_string(),
            parent_turn_id: "turn:old".to_string(),
            parent_session_id: "session:parent".to_string(),
            child_session_id: "session:parent::task::old".to_string(),
            workspace_mode: "isolated_write".to_string(),
            allowed_paths: vec![],
            reserved_requests: 4,
            state: "running".to_string(),
            created_at: now.clone(),
            updated_at: now.clone(),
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
            wall_clock_ms: None,
            tool_time_ms: None,
            detached: false,
            origin: None,
        })
        .expect("the durable record");
    store
        .task_record_result(TaskResultRow {
            task_id: "task:recorded-then-killed".to_string(),
            parent_turn_id: "turn:old".to_string(),
            result_revision: 1,
            kind: "committed".to_string(),
            summary: "the child finished its work before the process was killed".to_string(),
            result_ref: "task-result://task:recorded-then-killed/1".to_string(),
            artifact_refs: "[]".to_string(),
            verification_state: "verified".to_string(),
            base_digest: String::new(),
            changed_paths: "[]".to_string(),
            requests_used: 1,
            recorded_at: now.clone(),
            consumed_at: None,
            merge_committed_at: None,
            merge_claim_at: None,
        })
        .expect("the recorded result");

    let runner = Arc::new(RecordingRunner::default());
    let service = TaskService::new(TaskConfig::new(2), runner.clone(), root.join("tasks"))
        .with_store(store.clone());
    let report = service.reconcile_after_restart();
    assert_eq!(
        report.recovered,
        vec!["task:recorded-then-killed".to_string()],
        "{report:?}"
    );
    assert!(
        report.unknown.is_empty(),
        "a child that already recorded a result is not unknown: {report:?}"
    );
    assert!(report.rerun.is_empty(), "nothing is re-run: {report:?}");
    assert_eq!(runner.calls.load(Ordering::SeqCst), 0);

    let rows = store.task_children("turn:old").expect("rows");
    assert_eq!(
        rows[0].state, "committed",
        "the state is corrected to the recorded outcome: {rows:?}"
    );
    let results = store.task_results("turn:old").expect("results");
    assert_eq!(
        results.len(),
        1,
        "no second result was written: {results:?}"
    );
    assert_eq!(
        results[0].kind, "committed",
        "the recorded result was not overwritten: {results:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[derive(Default)]
struct RecordingRunner {
    calls: AtomicUsize,
}

impl ChildRunner for RecordingRunner {
    fn run(&self, _ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        self.calls.fetch_add(1, Ordering::SeqCst);
        Box::pin(async move { ChildRunOutcome::failed("this runner must not be called") })
    }
}

// ---------------------------------------------------------------------------
// ⑦ fold: one consumption, late results audited, verification not promoted
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_fold_consumes_a_result_once_and_audits_a_late_one() {
    let root = temp_dir("fold");

    // Two events with the same (parentTurnId, taskId, resultRevision) are one consumption.
    let events = vec![
        pet_harness::tasks::TaskEvent::new(
            pet_harness::tasks::TaskEventKind::Spawned,
            "task:a",
            "turn:fold",
            "session:parent::task::a",
            0,
            2,
            None,
        ),
        pet_harness::tasks::TaskEvent::new(
            pet_harness::tasks::TaskEventKind::Result,
            "task:a",
            "turn:fold",
            "session:parent::task::a",
            1,
            2,
            None,
        ),
        pet_harness::tasks::TaskEvent::new(
            pet_harness::tasks::TaskEventKind::Result,
            "task:a",
            "turn:fold",
            "session:parent::task::a",
            1,
            2,
            None,
        ),
    ];
    let folded = pet_harness::tasks::fold(&events, ParentPhase::Running, 8);
    assert_eq!(folded.consumed().len(), 1);
    assert_eq!(folded.merge_queue().len(), 1);
    assert!(folded
        .audits()
        .iter()
        .any(|audit| audit.kind == AuditKind::DuplicateResult));

    let late = pet_harness::tasks::fold(&events, ParentPhase::Terminal, 8);
    assert!(late.merge_queue().is_empty(), "a late result is not merged");
    assert!(late
        .audits()
        .iter()
        .any(|audit| audit.kind == AuditKind::ArrivedAfterParentTerminal));
    assert_eq!(
        late.parent_verification_state(),
        VerificationState::Unverified,
        "a child's verifier is not the parent's acceptance"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// ⑧ the tools really reach a turn, and the off switch really removes them
// ---------------------------------------------------------------------------

/// The panel's snapshot (`runtime.describe`) is where `offeredTools` lives, so that is where a
/// user-visible capability has to appear. This is the harness-level half of the contract: the
/// service being right is not the same as the model being offered the tool.
#[test]
fn the_task_tools_reach_the_turn_and_switch_off_at_zero() {
    let root = temp_dir("harness-wiring");
    let workspace = root.join("workspace");
    let mut config = pet_harness::HarnessConfig::new(root.join("root"), &workspace);
    config.profile_id = "profile:w16-d6".to_string();
    let harness = pet_harness::Harness::open(config).expect("the harness opens");
    let session = harness.instance_identity().session_id;
    let snapshot = harness
        .config_port()
        .expect("the harness owns its configuration")
        .describe(Some(&session))
        .expect("the panel snapshot");
    let offered: Vec<String> = snapshot["offeredTools"]
        .as_array()
        .expect("offeredTools is a list")
        .iter()
        .filter_map(Value::as_str)
        .map(str::to_string)
        .collect();
    for name in pet_tools::tasks::TOOL_NAMES {
        assert!(
            offered.iter().any(|offered| offered == name),
            "{name} has to be in the table the turn is offered: {offered:?}"
        );
    }
    // The rest of the table is still there: a new capability does not replace an old one.
    for name in ["fs.read", "fs.write", "exec.run"] {
        assert!(
            offered.iter().any(|offered| offered == name),
            "{name} vanished: {offered:?}"
        );
    }
    assert_eq!(
        harness.tasks().config().max_children(),
        2,
        "the default the ruling names is two children"
    );

    // Same build, subtasks off: no `task.*` at all, and nothing else changes.
    let off_root = temp_dir("harness-off");
    let off_workspace = off_root.join("workspace");
    let mut off_config = pet_harness::HarnessConfig::new(off_root.join("root"), &off_workspace);
    off_config.task_children = 0;
    let off = pet_harness::Harness::open(off_config).expect("the harness opens");
    let session = off.instance_identity().session_id;
    let off_snapshot = off
        .config_port()
        .expect("the harness owns its configuration")
        .describe(Some(&session))
        .expect("the panel snapshot");
    let off_offered: Vec<String> = off_snapshot["offeredTools"]
        .as_array()
        .expect("offeredTools is a list")
        .iter()
        .filter_map(Value::as_str)
        .map(str::to_string)
        .collect();
    assert!(
        off_offered.iter().all(|name| !name.starts_with("task.")),
        "switched off means no task tool: {off_offered:?}"
    );
    assert!(!off.tasks().enabled(), "and the service says so too");
    for name in pet_tools::tasks::TOOL_NAMES {
        assert!(
            off_snapshot["withheldTools"]
                .as_array()
                .expect("withheld tools")
                .iter()
                .any(|entry| entry["name"] == *name && entry["reason"] == "HG-U-TASKS"),
            "--task-children 0 must explain {name}: {off_snapshot}"
        );
    }
    let removed: Vec<&String> = offered
        .iter()
        .filter(|name| !off_offered.contains(name))
        .collect();
    assert_eq!(
        removed.len(),
        pet_tools::tasks::TOOL_NAMES.len(),
        "the switch removes exactly the task tools: {removed:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
    let _ = std::fs::remove_dir_all(&off_root);
}

// ---------------------------------------------------------------------------
// ⑨ the tool contract the model sees
// ---------------------------------------------------------------------------

fn tool_context(workspace: &Path, turn: &str) -> ToolContext {
    ToolContext {
        identity: Identity::new(
            "profile:test",
            "instance:d6",
            1,
            "backend:local",
            "session:parent",
            "branch:main",
        )
        .with_turn(turn)
        .with_operation("operation:1"),
        workspace_root: workspace.to_path_buf(),
        permission_revision: 1,
        non_interactive: false,
        outside_workspace: false,
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_task_tools_speak_the_designed_contract() {
    let root = temp_dir("tools");
    let workspace = root.join("workspace");
    let runner = ProcessChildRunner::new(&root);
    let service = TaskService::new(TaskConfig::new(2), runner, root.join("tasks"));
    let control: Arc<dyn pet_tools::tasks::TaskControl> = Arc::new(
        pet_harness::tasks::TaskControlBridge::new(Arc::clone(&service), Default::default()),
    );
    assert_eq!(
        pet_tools::tasks::TOOL_NAMES,
        &[
            "task.spawn",
            "task.list",
            "task.read",
            "task.cancel",
            // F3 Task 2: continue a terminal child on its own identity.
            "task.resume",
            "task.send",
            "task.merge"
        ]
    );
    let spawn = pet_tools::tasks::TaskSpawn::new(Arc::clone(&control));
    let descriptor = spawn.descriptor();
    assert_eq!(descriptor.name, "task.spawn");
    assert_eq!(descriptor.effect_class, EffectClass::Execute);
    assert_eq!(descriptor.approval_requirement, ApprovalRequirement::None);
    // An omitted child bound is not "unlimited" when the parent turn stated one: the model
    // plans from this text, so it has to say that the child inherits it.
    assert!(
        descriptor.description.contains("inherits that bound"),
        "the spawn description states the inheritance: {}",
        descriptor.description
    );
    let wall =
        &descriptor.parameters["properties"]["budget"]["properties"]["wallClockMs"]["description"];
    assert!(
        wall.as_str()
            .is_some_and(|text| text.contains("inherits the parent turn")),
        "the wallClockMs description states the inheritance: {wall}"
    );
    assert!(
        wall.as_str()
            .is_some_and(|text| text.contains("no upper cap")),
        "an explicit bound is not silently capped: {wall}"
    );
    // F3 Task 1 added the batch shape, so "the one required argument" is no longer a single
    // key: a call must carry **either** `task` (one child) **or** `tasks` (a batch). The parser
    // refuses a call that satisfies neither (`spawn_shape`), so the schema says the same thing.
    assert_eq!(
        descriptor.parameters["anyOf"],
        json!([{"required": ["task"]}, {"required": ["tasks"]}]),
        "either one job or a batch; neither is refused"
    );
    assert_eq!(
        descriptor.parameters["properties"]["tasks"]["maxItems"],
        json!(4),
        "a batch carries 2-4 jobs"
    );
    assert_eq!(
        descriptor.parameters["properties"]["workspaceMode"]["enum"],
        json!(["read_only", "isolated_write"]),
        "the two workspace modes are the contract"
    );

    service.begin_turn("turn:t1", &workspace, Some(12)).unwrap();
    let ctx = tool_context(&workspace, "turn:t1");
    let arguments = json!({"task": "look at the fixtures", "budget": {"modelRequests": 3}});
    let prepared = spawn
        .prepare(&arguments, &ctx)
        .expect("the call is well formed");
    let execution = spawn
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await;
    assert_eq!(
        execution.outcome,
        pet_kernel::event::Outcome::Succeeded,
        "{execution:?}"
    );
    let answer: Value =
        serde_json::from_slice(&execution.output.clone().expect("an answer")).expect("json");
    let task_id = answer["taskId"].as_str().expect("a task id").to_string();
    assert_eq!(answer["status"], json!("spawned"));
    assert_eq!(answer["grantedRequests"], json!(3));

    // task.list sees it, task.read says it is still running, and the id is the one spawn answered.
    let list = pet_tools::tasks::TaskList::new(Arc::clone(&control));
    let prepared = list.prepare(&json!({}), &ctx).expect("listed");
    let execution = list
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await;
    let listed: Value =
        serde_json::from_slice(&execution.output.clone().expect("an answer")).expect("json");
    assert_eq!(listed["children"][0]["taskId"], json!(task_id));

    let read = pet_tools::tasks::TaskRead::new(Arc::clone(&control));
    let prepared = read
        .prepare(&json!({"taskId": task_id}), &ctx)
        .expect("read");
    let execution = read
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await;
    let body: Value =
        serde_json::from_slice(&execution.output.clone().expect("an answer")).expect("json");
    assert_eq!(body["status"], json!("running"));
    assert_eq!(body.get("usage"), Some(&Value::Null));
    assert_eq!(body["usageUnavailableReason"], "not_settled");
    assert_eq!(listed["children"][0].get("usage"), body.get("usage"));
    assert_eq!(listed.get("childrenUsage"), Some(&Value::Null));
    assert!(
        body.get("summary").is_some() && body.get("resultRef").is_none(),
        "an unfinished child answers with its state, not with a result that does not exist: {body}"
    );

    // A spawn the service refuses comes back as an answer the model can act on.
    let refused = service
        .spawn(
            &pet_harness::tasks::ParentScope {
                request_bound: pet_harness::tasks::RequestBound::Work(12),
                ..scope("turn:t1", "session:parent", &workspace, 12)
            },
            SpawnRequest {
                task: "second".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: pet_harness::tasks::TaskBudget::requests(1),
                deadline_ms: None,
                role_id: None,
                detach: false,
                origin: Default::default(),
            },
        )
        .await;
    assert!(refused.is_ok(), "two children fit in the limit of two");
    let third = spawn
        .prepare(
            &json!({"task": "third", "budget": {"modelRequests": 1}}),
            &ctx,
        )
        .expect("well formed");
    let execution = spawn.execute(&third, ctx.clone(), CancelToken::new()).await;
    let body: Value =
        serde_json::from_slice(&execution.output.clone().expect("an answer")).expect("json");
    // F3 Task 2: the third spawn is accepted and **queued**; the answer says so, and says the
    // limit it is waiting behind, instead of pretending the call failed.
    assert_eq!(body["status"], json!("queued"));
    assert_eq!(
        body["queued"],
        json!(true),
        "the answer distinguishes 'waiting for a slot' from 'failed': {body}"
    );

    let cancel = pet_tools::tasks::TaskCancel::new(Arc::clone(&control));
    let prepared = cancel
        .prepare(&json!({"taskId": task_id}), &ctx)
        .expect("cancel");
    let execution = cancel
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await;
    let body: Value =
        serde_json::from_slice(&execution.output.clone().expect("an answer")).expect("json");
    assert_eq!(body["cancelRequested"], json!(true));
    assert_eq!(
        body["stopped"],
        json!(false),
        "requested is not stopped, and the answer says so"
    );

    let _ = service.cancel_parent("turn:t1").await;
    let _ = std::fs::remove_dir_all(&root);
}

struct W20MergeWriter;
impl ChildRunner for W20MergeWriter {
    fn run(&self, ctx: ChildRunContext, _: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async move {
            std::fs::write(
                ctx.workspace_root.join("same.txt"),
                ctx.instruction.as_bytes(),
            )
            .unwrap();
            ChildRunOutcome {
                kind: ResultKind::Committed,
                summary: ctx.instruction.clone(),
                changed_paths: vec![ChangedPath::modified(
                    "same.txt",
                    ctx.base["same.txt"].clone(),
                    pet_kernel::canonical::sha256_digest(ctx.instruction.as_bytes()),
                )],
                artifact_refs: vec![],
                verification_state: VerificationState::Unverified,
            }
        })
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn delivery_merge_preserves_divergent_and_stale_versions_and_consumes_once() {
    for (label, versions, parent_edit, conflict) in [
        ("same", vec!["agreed", "agreed"], None, false),
        ("different", vec!["first", "last"], None, true),
        ("stale", vec!["child"], Some("parent newer"), true),
    ] {
        let root = temp_dir(&format!("w20-{label}"));
        let workspace = root.join("workspace");
        std::fs::write(workspace.join("same.txt"), "base").unwrap();
        let service = TaskService::new(
            TaskConfig::new(2),
            Arc::new(W20MergeWriter),
            root.join("tasks"),
        );
        let parent = scope("turn:w20", "session:parent", &workspace, 12);
        for version in versions {
            service
                .spawn(
                    &parent,
                    SpawnRequest {
                        task: version.into(),
                        workspace_mode: WorkspaceMode::IsolatedWrite,
                        allowed_paths: vec![],
                        budget: pet_harness::tasks::TaskBudget::requests(2),
                        deadline_ms: None,
                        role_id: None,
                        detach: false,
                        origin: Default::default(),
                    },
                )
                .await
                .unwrap();
        }
        while service
            .list("turn:w20")
            .iter()
            .any(|child| !child.phase.is_terminal())
        {
            tokio::task::yield_now().await;
        }
        if let Some(text) = parent_edit {
            std::fs::write(workspace.join("same.txt"), text).unwrap();
        }
        let identity = Identity::new(
            "profile:test",
            "instance:d6",
            1,
            "backend:local",
            "session:parent",
            "branch:parent",
        )
        .with_turn("turn:w20");
        let plan = service.prepare_merge(&identity).await.unwrap().unwrap();
        assert_eq!(
            std::fs::read_to_string(workspace.join("same.txt")).unwrap(),
            parent_edit.unwrap_or("base"),
            "preparing must never write"
        );
        let result = service
            .commit_merge(&identity, &plan.digest)
            .details
            .unwrap();
        assert_eq!(
            !result["conflicts"].as_array().unwrap().is_empty(),
            conflict,
            "{result}"
        );
        assert_eq!(
            std::fs::read_to_string(workspace.join("same.txt")).unwrap(),
            if conflict {
                parent_edit.unwrap_or("base")
            } else {
                "agreed"
            }
        );
        if !conflict {
            assert!(
                service.prepare_merge(&identity).await.unwrap().is_none(),
                "same result revision is consumed once"
            );
            assert_ne!(
                service.commit_merge(&identity, &plan.digest).outcome,
                pet_kernel::Outcome::Succeeded,
                "consumed plan cannot commit again"
            );
        } else {
            assert!(
                !plan.conflicts.is_empty(),
                "unresolved candidates remain available"
            );
        }
        let _ = std::fs::remove_dir_all(root);
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn frozen_merge_refuses_changed_inputs_and_never_writes_before_commit() {
    let root = temp_dir("w20-frozen-contract");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("same.txt"), "base").unwrap();
    let service = TaskService::new(
        TaskConfig::new(2),
        Arc::new(W20MergeWriter),
        root.join("tasks"),
    );
    let parent = scope("turn:frozen", "session:parent", &workspace, 12);
    let receipt = service
        .spawn(
            &parent,
            SpawnRequest {
                task: "child bytes".into(),
                workspace_mode: WorkspaceMode::IsolatedWrite,
                allowed_paths: vec![],
                budget: pet_harness::tasks::TaskBudget::requests(2),
                deadline_ms: None,
                role_id: None,
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .unwrap();
    while service.read(&receipt.task_id).is_none() {
        tokio::task::yield_now().await;
    }
    let identity = Identity::new(
        "profile:test",
        "instance:d6",
        1,
        "backend:local",
        "session:parent",
        "branch:parent",
    )
    .with_turn("turn:frozen");
    let proposal = service.prepare_merge(&identity).await.unwrap().unwrap();
    assert_eq!(std::fs::read(workspace.join("same.txt")).unwrap(), b"base");
    assert_ne!(
        service.commit_merge(&identity, "sha256:wrong").outcome,
        pet_kernel::Outcome::Succeeded
    );
    assert_eq!(std::fs::read(workspace.join("same.txt")).unwrap(), b"base");
    std::fs::write(workspace.join("same.txt"), "parent changed while approving").unwrap();
    assert!(service.recheck_merge(&identity, &proposal.digest).is_err());
    assert_ne!(
        service.commit_merge(&identity, &proposal.digest).outcome,
        pet_kernel::Outcome::Succeeded
    );
    assert_eq!(
        std::fs::read(workspace.join("same.txt")).unwrap(),
        b"parent changed while approving"
    );
    std::fs::write(workspace.join("same.txt"), "base").unwrap();
    let source = pet_harness::tasks::model::child_workspace(&root.join("tasks"), &receipt.task_id)
        .join("same.txt");
    std::fs::write(source, "changed source").unwrap();
    assert!(service.recheck_merge(&identity, &proposal.digest).is_err());
    assert_ne!(
        service.commit_merge(&identity, &proposal.digest).outcome,
        pet_kernel::Outcome::Succeeded
    );
    assert_eq!(std::fs::read(workspace.join("same.txt")).unwrap(), b"base");
    let _ = std::fs::remove_dir_all(root);
}
