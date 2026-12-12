//! H0-W68-D2: a child task cannot run unbounded (design §8.3 "deadline", §16.3 "预算与取消").
//!
//! Before this batch a child could only run out of **requests**: a child stuck in one tool, or a
//! runner that never returns, held a slot, a budget reservation and a process tree for as long as
//! the process lived. §8.3 makes "deadline" one of the gates that allow subtasks to exist at all,
//! so the bound is not a nicety.
//!
//! Four cases, each of which fails when the rule is broken rather than when a number moves:
//!
//! 1. **A normal child finishes** inside its bounds and the receipt states the numbers that will
//!    actually be enforced (not the ones the caller asked for).
//! 2. **The wall clock runs out** on a runner that ignores its cancel token entirely: the child
//!    ends `failed` with the deadline named, its registered process is terminated, and the whole
//!    thing takes about the deadline rather than the runner's own patience.
//! 3. **The tool-time allowance runs out** inside a real child turn: one call that would run past
//!    it is cut short, the turn stops, and the result names the tool dimension — not "cancelled".
//! 4. **A parent cancel still wins**: a stop the user asked for is `cancelled`, never dressed up
//!    as a deadline failure, and the tree is quiescent afterwards.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_harness::tasks::{
    ChildLimits, ChildRunContext, ChildRunOutcome, ChildRunner, ParentScope, RegisteredProcess,
    ResultKind, SpawnRequest, TaskBudget, TaskConfig, TaskService, WorkspaceMode,
    CANCEL_REASON_DEADLINE, DEFAULT_CHILD_TOOL_IDLE_SECONDS, MIN_CHILD_WALL_CLOCK_MS,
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

// ---------------------------------------------------------------------------
// helpers
// ---------------------------------------------------------------------------

fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-w68-d2-{label}-{}-{}",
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
        "instance:w68",
        1,
    ))
    .expect("store opens")
}

fn scope(turn: &str, session: &str, workspace: &Path, pool: u64) -> ParentScope {
    ParentScope::turn(turn, session, workspace, pool)
}

fn request(task: &str, budget: TaskBudget, deadline_ms: Option<u64>) -> SpawnRequest {
    SpawnRequest {
        task: task.to_string(),
        workspace_mode: WorkspaceMode::ReadOnly,
        allowed_paths: Vec::new(),
        budget,
        deadline_ms,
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

async fn settled(
    service: &Arc<TaskService>,
    turn: &str,
    task_id: &str,
) -> pet_harness::tasks::ChildState {
    wait_until(
        || {
            service
                .child(task_id)
                .map(|child| child.phase.is_terminal())
                .unwrap_or(false)
        },
        &format!("{task_id} to settle"),
    )
    .await;
    let child = service.child(task_id).expect("the child exists");
    let _ = turn;
    child
}

// ---------------------------------------------------------------------------
// runners
// ---------------------------------------------------------------------------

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

/// A real operating-system process the child registers, so "terminated" is a fact about the OS
/// and not about a flag.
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

/// Starts a real probe process and then **ignores its cancel token** — the runner a deadline
/// exists for. It registers the process and waits far longer than any deadline in this file.
struct StubbornRunner {
    root: PathBuf,
    started: AtomicUsize,
    pid_log: Mutex<Vec<PathBuf>>,
}

impl StubbornRunner {
    fn new(root: &Path) -> Arc<StubbornRunner> {
        Arc::new(StubbornRunner {
            root: root.to_path_buf(),
            started: AtomicUsize::new(0),
            pid_log: Mutex::new(Vec::new()),
        })
    }

    fn started(&self) -> usize {
        self.started.load(Ordering::SeqCst)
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
            let log = self
                .root
                .join(format!("{}.pid", ctx.task_id.replace(':', "_")));
            let _ = std::fs::write(&log, pid.to_string());
            self.pid_log.lock().expect("pid log").push(log);
            ctx.processes.register(
                ctx.task_id.clone(),
                Arc::new(ChildProcess {
                    child: Mutex::new(child),
                    command: format!("probe {pid}"),
                }),
            );
            // Deliberately deaf: `_cancel` is dropped on purpose, because a runner that honours
            // its token is the easy case and the deadline is for this one.
            tokio::time::sleep(Duration::from_secs(60)).await;
            ChildRunOutcome::failed("waited the whole minute")
        })
    }
}

// ---------------------------------------------------------------------------
// 1. a normal child finishes inside its bounds
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_normal_child_finishes_and_the_receipt_states_the_enforced_bounds() {
    let root = temp_dir("normal");
    let workspace = root.join("workspace");
    let service = TaskService::new(
        TaskConfig::new(2),
        Arc::new(QuickRunner),
        root.join("tasks"),
    );
    let scope = scope("turn:t1", "session:parent", &workspace, 12);

    // An explicit hour is an hour: there is no silent 30-minute cap. The tool allowance is
    // still clamped to the wall clock, because one larger than the deadline is no bound.
    const HOUR_MS: u64 = 60 * 60 * 1000;
    let asked = TaskBudget::requests(2)
        .with_wall_clock_ms(HOUR_MS)
        .with_tool_seconds(DEFAULT_CHILD_TOOL_IDLE_SECONDS * 40);
    let receipt = service
        .spawn(&scope, request("one job", asked, None))
        .await
        .expect("spawned");
    assert_eq!(
        receipt.wall_clock_ms, HOUR_MS,
        "an explicit hour is granted as stated, not truncated to a legacy cap"
    );
    assert_eq!(
        receipt.tool_time_ms, HOUR_MS,
        "tool time can never exceed the wall clock, so the ask above it is clamped to it"
    );

    let child = settled(&service, "turn:t1", &receipt.task_id).await;
    assert_eq!(
        child.phase.as_str(),
        "settled",
        "the child is not left running"
    );
    let result = child.result.expect("a result");
    assert_eq!(result.kind, ResultKind::Committed, "{result:?}");
    assert!(
        result.summary.contains("one job"),
        "the parent gets the child's own summary: {result:?}"
    );
    assert_eq!(child.wall_clock_ms, receipt.wall_clock_ms);
    assert_eq!(child.tool_time_ms, receipt.tool_time_ms);

    let tree = service.tree("turn:t1");
    assert_eq!(
        tree["children"][0]["wallClockMs"],
        json!(receipt.wall_clock_ms)
    );
    assert_eq!(
        tree["children"][0]["toolTimeMs"],
        json!(receipt.tool_time_ms)
    );
    assert_eq!(tree["children"][0]["toolTimeExhausted"], json!(false));

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 2. the wall clock runs out on a runner that ignores its token
// ---------------------------------------------------------------------------

#[tokio::test]
async fn the_wall_clock_ends_a_child_that_ignores_its_token_and_names_the_deadline() {
    let root = temp_dir("deadline");
    let workspace = root.join("workspace");
    let runner = StubbornRunner::new(&root);
    let service = TaskService::new(
        TaskConfig::new(2),
        Arc::clone(&runner) as Arc<dyn ChildRunner>,
        root.join("tasks"),
    );
    let scope = scope("turn:t1", "session:parent", &workspace, 12);

    let started = Instant::now();
    let receipt = service
        .spawn(
            &scope,
            request(
                "hold the probe open",
                TaskBudget::requests(2),
                // The floor the resolver allows: one second. Anything shorter is a race with
                // spawn, not a bound on work.
                Some(MIN_CHILD_WALL_CLOCK_MS),
            ),
        )
        .await
        .expect("spawned");
    assert_eq!(receipt.wall_clock_ms, MIN_CHILD_WALL_CLOCK_MS);
    wait_until(|| runner.started() == 1, "the child to start").await;

    let child = settled(&service, "turn:t1", &receipt.task_id).await;
    let elapsed = started.elapsed();
    assert!(
        elapsed < Duration::from_secs(20),
        "the deadline ended the child; the runner alone would have waited 60 s ({elapsed:?})"
    );

    let result = child.result.clone().expect("a result");
    assert_eq!(
        result.kind,
        ResultKind::Failed,
        "a deadline that runs out is a failure, never a success and never a silent drop: {result:?}"
    );
    assert!(
        result.summary.contains("wall-clock deadline"),
        "the summary names the dimension that ran out: {}",
        result.summary
    );
    assert!(
        result
            .summary
            .contains(&format!("{MIN_CHILD_WALL_CLOCK_MS} ms")),
        "and the number it ran out at: {}",
        result.summary
    );
    assert!(
        result.summary.contains("terminated"),
        "and says what happened to the process tree: {}",
        result.summary
    );
    assert!(
        result.summary.contains("not a success"),
        "the wording cannot be read as a success: {}",
        result.summary
    );

    // The durable line says *which* bound it was: "failed" alone would send a parent back to
    // the same hanging plan.
    let events = service.events("turn:t1");
    let note = events
        .iter()
        .rev()
        .find(|event| event.kind.as_str() == "task_result")
        .and_then(|event| event.note.clone())
        .expect("the result line carries a note");
    assert!(
        note.starts_with("failed") && note.contains(CANCEL_REASON_DEADLINE),
        "the durable note names the deadline: {note}"
    );

    // Nothing is left running: the probe process the child started was terminated, and the
    // registry can prove it.
    assert_eq!(
        service.processes().still_running(),
        Vec::<String>::new(),
        "a child ended by its deadline must not leave its process tree behind"
    );
    assert_eq!(child.phase.as_str(), "settled", "settled, not 'unknown'");

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 3. the tool-time allowance runs out inside a real child turn
// ---------------------------------------------------------------------------

const LIMITS: ModelLimits = ModelLimits {
    context_window: 131_072,
    max_output_tokens: 8_192,
};

/// Asks for one `slow.tool` call, then answers. The tool is what a stuck child looks like.
struct SlowToolProvider {
    calls: AtomicUsize,
}

impl Provider for SlowToolProvider {
    fn provider_id(&self) -> &str {
        "test-w68-slow"
    }

    fn default_model_id(&self) -> &str {
        "test-w68-model"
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
                    tool_name: "slow.tool".to_string(),
                    arguments: json!({}),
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

/// A tool that takes much longer than the allowance it is charged against.
struct SlowTool {
    ran_for: Mutex<Duration>,
}

impl Tool for SlowTool {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "slow.tool".to_string(),
            implementation_version: "slow.tool/1".to_string(),
            effect_class: EffectClass::Read,
            risk_level: pet_kernel::event::RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: 600_000,
            max_output_bytes: 4_096,
            approval_requirement: ApprovalRequirement::None,
            description: "Test tool: sleeps far longer than the child's tool allowance."
                .to_string(),
            parameters: json!({"type": "object", "properties": {}}),
        }
    }

    fn prepare(
        &self,
        arguments: &Value,
        ctx: &ToolContext,
    ) -> Result<PreparedCall, pet_kernel::ports::ToolError> {
        use pet_kernel::ports::ToolError;
        let operation_id =
            ctx.identity.operation_id.clone().ok_or_else(|| {
                ToolError::internal("the operation id must be bound before prepare")
            })?;
        Ok(PreparedCall {
            operation_id,
            tool_name: "slow.tool".to_string(),
            tool_implementation_version: "slow.tool/1".to_string(),
            arguments: arguments.clone(),
            arguments_digest: pet_kernel::canonical::payload_digest(arguments)
                .map_err(|error| ToolError::invalid_input(error.to_string()))?,
            target: pet_kernel::ToolTarget {
                target_kind: TargetKind::Unknown,
                normalized_target: Some("slow.tool".to_string()),
                version_state: Some(VersionState::Unknown),
                target_version: None,
            },
            observation: Some(TargetObservation {
                normalized: "slow.tool".to_string(),
                target_kind: TargetKind::Unknown,
                version_state: VersionState::Unknown,
                version: None,
                object_identity: Some(format!("slow.tool:{}", ctx.identity.session_id)),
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
            let started = Instant::now();
            tokio::time::sleep(Duration::from_secs(30)).await;
            *self.ran_for.lock().expect("ran_for") = started.elapsed();
            ToolExecution::succeeded("the slow tool finished", Vec::new())
        })
    }
}

fn child_parts(
    store: &Store,
    provider: Arc<dyn Provider>,
    slow: Arc<SlowTool>,
) -> (
    Arc<pet_harness::tasks::TurnChildRunner>,
    Arc<Mutex<Option<pet_harness::tasks::TaskRunnerParts>>>,
) {
    let parts = Arc::new(Mutex::new(None));
    let runner = Arc::new(pet_harness::tasks::TurnChildRunner::new(Arc::clone(&parts)));
    let store_for_parts = store.clone();
    let tools: Arc<dyn Fn(&Path) -> ToolRegistry + Send + Sync> =
        Arc::new(move |_workspace: &Path| {
            let mut registry = ToolRegistry::new();
            registry.register(slow.clone());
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
        policy: PolicyConfig::for_workspace("", 1),
        loop_config,
        verifier: Arc::new(pet_loop::ProcessVerifier::new()),
        approvals: Arc::new(RefusingBroker),
        display: None,
        tools,
        context_memory: None,
    });
    (runner, parts)
}

#[tokio::test]
async fn the_tool_time_allowance_stops_a_child_stuck_in_one_call() {
    let root = temp_dir("toolclock");
    let workspace = root.join("workspace");
    let store = open_store(&root, "toolclock");
    let provider: Arc<dyn Provider> = Arc::new(SlowToolProvider {
        calls: AtomicUsize::new(0),
    });
    let slow = Arc::new(SlowTool {
        ran_for: Mutex::new(Duration::ZERO),
    });
    let (runner, _parts) = child_parts(&store, provider, Arc::clone(&slow));
    let service = TaskService::new(TaskConfig::new(2), runner, root.join("tasks"));
    let scope = scope("turn:t1", "session:parent", &workspace, 12);

    let started = Instant::now();
    let budget = TaskBudget::requests(4).with_tool_seconds(1);
    let receipt = service
        .spawn(&scope, request("call the slow tool", budget, None))
        .await
        .expect("spawned");
    assert_eq!(receipt.tool_time_ms, 1_000, "the allowance the child got");

    let child = settled(&service, "turn:t1", &receipt.task_id).await;
    let elapsed = started.elapsed();
    assert!(
        elapsed < Duration::from_secs(20),
        "one call bounded by the allowance, not by the tool's own 30 s: {elapsed:?}"
    );

    let result = child.result.clone().expect("a result");
    assert_eq!(
        result.kind,
        ResultKind::Failed,
        "a tool-time overrun is a failure with a name, not a cancel and not a success: {result:?}"
    );
    assert!(
        result.summary.contains("tool-time allowance"),
        "the summary names the tool dimension: {}",
        result.summary
    );
    assert!(
        result.summary.contains("slow.tool"),
        "and the call that used the rest of it: {}",
        result.summary
    );
    assert!(
        *slow.ran_for.lock().expect("ran_for") == Duration::ZERO,
        "the call was cut short before it finished, so it never recorded its own completion"
    );

    let tree = service.tree("turn:t1");
    assert_eq!(
        tree["children"][0]["toolTimeExhausted"],
        json!(true),
        "the tree says the allowance is gone, not just 'settled': {tree}"
    );

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 4. the user's stop is still a cancel, not a deadline
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_parent_cancel_reports_cancelled_even_when_a_deadline_would_have_fired() {
    let root = temp_dir("cancel");
    let workspace = root.join("workspace");
    let runner = StubbornRunner::new(&root);
    let service = TaskService::new(
        TaskConfig::new(2),
        Arc::clone(&runner) as Arc<dyn ChildRunner>,
        root.join("tasks"),
    );
    let scope = scope("turn:t1", "session:parent", &workspace, 12);
    let receipt = service
        .spawn(
            &scope,
            request("hold the probe open", TaskBudget::requests(2), Some(60_000)),
        )
        .await
        .expect("spawned");
    wait_until(|| runner.started() == 1, "the child to start").await;

    let report = service.cancel_parent("turn:t1").await;
    // The record exists even though the runner never came back: a child left looking "busy"
    // after the user pressed stop is the fake busy this lane is about.
    assert_eq!(
        (report.settled, report.results_drained),
        (1, 1),
        "the child was settled and its result drained: {report:?}"
    );
    assert!(
        report.processes_still_running.is_empty(),
        "and its process tree is gone: {report:?}"
    );
    // Conservative on purpose: the drain did not get the runner's own confirmation, so the
    // service refuses to call the turn quiet. "We wrote a row" is not "it stopped".
    assert!(
        !report.quiescent,
        "a runner that ignored its cancellation keeps the report not-quiescent: {report:?}"
    );
    let child = service.child(&receipt.task_id).expect("the child exists");
    let result = child.result.clone().expect("a result");
    assert_eq!(
        result.kind,
        ResultKind::Cancelled,
        "the user's stop is a cancel; a deadline that had not fired yet must not relabel it: {result:?}"
    );
    assert!(
        !result.summary.contains("wall-clock deadline"),
        "and its report never claims a bound ran out: {}",
        result.summary
    );
    assert_eq!(
        service.processes().still_running(),
        Vec::<String>::new(),
        "the probe was terminated"
    );

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// the resolver's own arithmetic, which the four cases above rely on
// ---------------------------------------------------------------------------

#[test]
fn the_defaults_are_stated_and_the_clamps_cannot_be_bypassed() {
    // Nothing stated: no total wall clock and no cumulative tool allowance. A zero is
    // "unstated", not "instant" and not a hidden ten-minute / five-minute default.
    let limits = ChildLimits::resolve(&TaskBudget::default(), None);
    assert_eq!(limits.wall_clock_ms, 0);
    assert_eq!(limits.tool_time_ms(), 0);
    assert_eq!(
        limits.tool_idle_ms(),
        DEFAULT_CHILD_TOOL_IDLE_SECONDS * 1_000,
        "one call is still bounded by no progress"
    );

    // The same zero spelling on an explicit builder is the same statement.
    let zeros = TaskBudget::requests(1)
        .with_wall_clock_ms(0)
        .with_tool_seconds(0);
    let limits = ChildLimits::resolve(&zeros, None);
    assert_eq!(limits.wall_clock_ms, 0);

    // The tighter of the ask and the host's cap wins.
    let ask = TaskBudget::requests(1).with_wall_clock_ms(600_000);
    assert_eq!(
        ChildLimits::resolve(&ask, Some(5_000)).wall_clock_ms,
        5_000,
        "a host cap below the ask wins"
    );
    assert_eq!(
        ChildLimits::resolve(&ask, Some(900_000)).wall_clock_ms,
        600_000,
        "a host cap above the ask does not extend it"
    );

    // An explicit ask cannot be shorter than the floor or above the ceiling.
    let tiny = TaskBudget::requests(1).with_wall_clock_ms(1);
    assert_eq!(
        ChildLimits::resolve(&tiny, None).wall_clock_ms,
        MIN_CHILD_WALL_CLOCK_MS
    );
    let huge = TaskBudget::requests(1).with_wall_clock_ms(u64::MAX);
    assert_eq!(
        ChildLimits::resolve(&huge, None).wall_clock_ms,
        u64::MAX,
        "there is no upper clamp: the stated number is the bound"
    );

    // Tool time never contradicts the wall clock.
    let narrow = TaskBudget::requests(1)
        .with_wall_clock_ms(3_000)
        .with_tool_seconds(600);
    let limits = ChildLimits::resolve(&narrow, None);
    assert_eq!(limits.wall_clock_ms, 3_000);
    assert_eq!(
        limits.tool_time_ms(),
        3_000,
        "a tool allowance above the wall clock is the wall clock"
    );

    // The clock itself charges and reports what used it.
    let clock = pet_harness::tasks::ToolClock::new(100);
    assert_eq!(clock.remaining(), Duration::from_millis(100));
    clock.charge(Duration::from_millis(60));
    assert_eq!(clock.remaining(), Duration::from_millis(40));
    assert!(!clock.tripped());
    clock.trip("slow.tool");
    assert!(clock.tripped());
    assert_eq!(clock.tripped_tool().as_deref(), Some("slow.tool"));
    assert!(clock.limit_report().contains("slow.tool"));

    // With no stated total, completed calls are progress: a long child never runs out, but a
    // single call that makes no progress still has a bound.
    let gated = pet_harness::tasks::ToolClock::new_progress_gated(1_000);
    for _ in 0..10 {
        gated.charge(Duration::from_millis(900));
        gated.note_progress();
    }
    assert_eq!(gated.remaining(), Duration::from_millis(1_000));
    assert!(!gated.tripped());
    gated.charge(Duration::from_millis(1_000));
    assert_eq!(gated.remaining(), Duration::ZERO);
    assert!(gated.limit_report().contains("no progress"));
}

/// The child's own instructions quote the bounds, because a bound a child cannot see is one it
/// runs into blindly.
#[test]
fn the_child_is_told_both_bounds() {
    let limits = ChildLimits::resolve(&TaskBudget::default(), None);
    let ctx = ChildRunContext {
        task_id: "task:1".to_string(),
        parent_turn_id: "turn:t".to_string(),
        child_session_id: "session:c".to_string(),
        child_branch_id: "branch:c".to_string(),
        instruction: "look".to_string(),
        workspace_mode: WorkspaceMode::ReadOnly,
        workspace_root: PathBuf::from("."),
        allowed_paths: Vec::new(),
        granted_requests: 3,
        limits,
        brief: None,
        base_digest: String::new(),
        base: Arc::new(BTreeMap::new()),
        pool: Arc::new(Mutex::new(pet_harness::tasks::BudgetPool::new("turn:t", 4))),
        processes: Arc::new(pet_harness::tasks::ProcessRegistry::new()),
        run_index: 0,
    };
    let section = pet_harness::tasks::child_system_section(&ctx);
    assert!(
        section.contains("no fixed wall-clock limit")
            && section.contains("no fixed total inside tools")
            && section.contains("5 min")
            && section.contains("3 model"),
        "the child reads its own bounds without being told a false total: {section}"
    );
}
