//! P1-9: one reply's read-only calls may be dispatched together.
//!
//! `ToolDescriptor::concurrent_safe` was written into every `tool_call` record and read by
//! nobody: the loop dispatched a reply's calls strictly one after another, so the declaration
//! was a promise no dispatcher kept. This file pins the three facts that make it live:
//!
//! * `LoopConfig::parallel_read_only` defaults to `true`, and `HarnessConfig` inherits it;
//! * with the switch explicitly off (`parallel_read_only: false`) dispatch is the old serial
//!   one — call A starts and finishes before call B starts;
//! * with the switch on (default), a contiguous run of batchable `read_only && concurrent_safe`
//!   calls is really in flight at the same time and **each** still writes its own `tool_call`
//!   and its own `tool_result`, paired under its own operation id;
//! * a tool that can change the workspace, or whose `concurrent_safe` declaration is excluded
//!   in `pet_loop::parallel`, never shares a batch, whatever the switch says.
//!
//! The overlap assertions read a log the probes append to (`start <name>` / `end <name>`),
//! not a duration: a timing threshold would pass on a fast machine with a serial dispatcher
//! and fail on a slow one with a concurrent one.

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};

use pet_kernel::event::{Category, EffectClass, ErrorClass, Outcome, RiskLevel};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, PreparedCall, RecheckOutcome, Tool, ToolContext, ToolDescriptor,
    ToolError, ToolExecution, ToolRegistry,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-p1-9-{label}-{}-{}",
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

/// The log both the probes and the assertions read.
type Log = Arc<Mutex<Vec<String>>>;

/// A tool that says when it started and when it finished, and stays "running" long enough
/// that a second call would visibly overlap if the dispatcher let it.
struct Probe {
    name: &'static str,
    effect_class: EffectClass,
    read_only: bool,
    concurrent_safe: bool,
    log: Log,
    /// Set on the probe that must fail: the batch's other calls still have to run.
    fails: bool,
    /// The file a writing probe claims, when it has one. A `write` record is only legal with
    /// a target version, so a writer without a path cannot be dispatched at all.
    path: Option<PathBuf>,
}

impl Probe {
    fn read(name: &'static str, log: &Log) -> Probe {
        Probe {
            name,
            effect_class: EffectClass::Read,
            read_only: true,
            concurrent_safe: true,
            log: Arc::clone(log),
            fails: false,
            path: None,
        }
    }

    fn failing_read(name: &'static str, log: &Log) -> Probe {
        Probe {
            fails: true,
            ..Probe::read(name, log)
        }
    }

    fn write(name: &'static str, log: &Log, path: PathBuf) -> Probe {
        Probe {
            name,
            effect_class: EffectClass::Write,
            read_only: false,
            concurrent_safe: false,
            log: Arc::clone(log),
            fails: false,
            path: Some(path),
        }
    }
}

impl Tool for Probe {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: self.name.to_string(),
            implementation_version: "1".to_string(),
            effect_class: self.effect_class,
            risk_level: RiskLevel::Low,
            read_only: self.read_only,
            concurrent_safe: self.concurrent_safe,
            timeout_ms: 5_000,
            max_output_bytes: 4_096,
            approval_requirement: ApprovalRequirement::None,
            description: self.name.to_string(),
            parameters: json!({"type": "object", "properties": {}}),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        Ok(PreparedCall {
            question: None,
            operation_id: ctx.identity.operation_id.clone().unwrap_or_default(),
            tool_name: self.name.to_string(),
            tool_implementation_version: "1".to_string(),
            arguments: arguments.clone(),
            arguments_digest: pet_kernel::canonical::payload_digest(arguments)
                .map_err(|error| ToolError::invalid_input(error.to_string()))?,
            target: pet_kernel::ToolTarget {
                target_kind: if self.path.is_some() {
                    pet_kernel::TargetKind::File
                } else {
                    pet_kernel::TargetKind::Unknown
                },
                normalized_target: self.path.as_deref().map(display),
                version_state: self.path.as_ref().map(|_| pet_kernel::VersionState::Absent),
                target_version: self.path.as_ref().map(|_| None),
            },
            observation: self
                .path
                .as_deref()
                .map(|path| pet_kernel::ports::TargetObservation {
                    normalized: display(path),
                    target_kind: pet_kernel::TargetKind::File,
                    version_state: pet_kernel::VersionState::Absent,
                    version: None,
                    object_identity: Some("file:p19".to_string()),
                }),
            exec: None,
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
        _cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            self.log
                .lock()
                .unwrap()
                .push(format!("start {}", self.name));
            // A real yield point, so a dispatcher that runs two of these can actually
            // interleave them and a serial one cannot.
            tokio::time::sleep(Duration::from_millis(15)).await;
            self.log.lock().unwrap().push(format!("end {}", self.name));
            if self.fails {
                return ToolExecution {
                    outcome: Outcome::Failed,
                    summary: format!("{} failed as its script said", self.name),
                    output: None,
                    output_digest: None,
                    exit_code: Some(1),
                    error_class: Some(ErrorClass::Unknown),
                    truncated: false,
                    execution_quiescent: true,
                    side_effect_started: true,
                    details: None,
                };
            }
            ToolExecution::succeeded(format!("{} ran", self.name), b"ok".to_vec())
        })
    }
}

struct Fixture {
    root: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
    log: Log,
}

impl Fixture {
    fn new(label: &str, script: Script) -> Fixture {
        let root = temp_root(label);
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:p19",
            "instance:p19",
            1,
        ))
        .expect("store opens");
        let provider = Arc::new(ScriptedProvider::new(script));
        let identity = Identity::new(
            "profile:p19",
            "instance:p19",
            1,
            "backend:local-harness",
            "session:s1",
            "branch:b1",
        )
        .with_turn("turn:t1");
        Fixture {
            root,
            store,
            provider,
            identity,
            log: Arc::new(Mutex::new(Vec::new())),
        }
    }

    fn workspace(&self) -> PathBuf {
        self.root.join("workspace")
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }

    /// Runs one turn with the given tool table and the given loop configuration.
    async fn run(
        &self,
        tools: ToolRegistry,
        parallel_read_only: bool,
        text: &str,
    ) -> pet_loop::TurnReport {
        let mut config = self.default_config();
        config.parallel_read_only = parallel_read_only;
        self.run_with(tools, config, self.control(CancelToken::new()), text)
            .await
    }

    /// The runner configuration a production caller gets from `LoopConfig::default()`,
    /// with only the provider/model and interaction shape filled in. `parallel_read_only`
    /// is deliberately left at its build default.
    fn default_config(&self) -> LoopConfig {
        LoopConfig {
            provider_id: self.provider.script().provider_id.clone(),
            model_id: self.provider.script().model_id.clone(),
            interactive: true,
            ui_available: true,
            mode: pet_kernel::ports::PermissionMode::Interactive,
            ..LoopConfig::default()
        }
    }

    fn control(&self, cancel: CancelToken) -> TurnControl {
        TurnControl {
            cancel,
            display: Arc::new(pet_loop::NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    fn runner(&self, tools: ToolRegistry, config: LoopConfig) -> TurnRunner {
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            tools,
            PolicyConfig::for_workspace(&display(&self.workspace()), 1)
                .journal_root(&display(&self.root.join("store"))),
            Arc::new(ProcessVerifier::new()),
            config,
        )
    }

    fn request(&self, text: &str) -> TurnRequest {
        let payload = json!({"text": text, "verification": null});
        let dedup = DedupKey::from_identity(&self.identity, "submission:sub1");
        let receipt = match self
            .store
            .accept_submission(&dedup, &payload, "receipt:r1", None)
            .expect("accept")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        };
        TurnRequest {
            identity: self.identity.clone(),
            submission_id: "submission:sub1".to_string(),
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

    async fn run_with(
        &self,
        tools: ToolRegistry,
        config: LoopConfig,
        control: TurnControl,
        text: &str,
    ) -> pet_loop::TurnReport {
        self.runner(tools, config)
            .run_turn(self.request(text), control)
            .await
            .expect("turn runs")
    }

    fn events(&self) -> Vec<pet_kernel::EventEnvelope> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
    }

    /// `(toolName, outcome, pairState)` per `tool_result`, in the order they were written.
    fn results(&self) -> Vec<(String, String, String)> {
        self.events()
            .into_iter()
            .filter(|event| event.category == Category::ToolResult)
            .map(|event| {
                (
                    event.identity.operation_id.clone().unwrap_or_default(),
                    event.payload["outcome"].as_str().unwrap_or("").to_string(),
                    event.payload["pairState"]
                        .as_str()
                        .unwrap_or("")
                        .to_string(),
                )
            })
            .collect()
    }

    fn calls(&self) -> Vec<String> {
        self.events()
            .into_iter()
            .filter(|event| event.category == Category::ToolCall)
            .map(|event| event.payload["toolName"].as_str().unwrap_or("").to_string())
            .collect()
    }

    fn log(&self) -> Vec<String> {
        self.log.lock().unwrap().clone()
    }
}

fn registry(probes: Vec<Probe>) -> ToolRegistry {
    let mut registry = ToolRegistry::new();
    for probe in probes {
        registry.register(Arc::new(probe));
    }
    registry
}

fn call(name: &str) -> ScriptedToolCall {
    ScriptedToolCall {
        name: name.to_string(),
        arguments: json!({}),
        delay_ms: None,
    }
}

/// With the switch explicitly off, dispatch is the old serial behaviour: one call at a
/// time, in the order the model asked for them.
#[tokio::test(flavor = "multi_thread")]
async fn with_the_switch_off_two_read_only_calls_run_one_after_the_other() {
    let fixture = Fixture::new(
        "serial",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![call("probe.a"), call("probe.b")]),
            ScriptedTurn::text("both reads ran"),
        ]),
    );
    let tools = registry(vec![
        Probe::read("probe.a", &fixture.log),
        Probe::read("probe.b", &fixture.log),
    ]);
    let report = fixture.run(tools, false, "read two things").await;

    assert_eq!(
        fixture.log(),
        vec![
            "start probe.a",
            "end probe.a",
            "start probe.b",
            "end probe.b"
        ],
        "with parallel_read_only off the dispatch has to be the serial one it always was"
    );
    assert_eq!(
        fixture.calls(),
        vec!["probe.a".to_string(), "probe.b".to_string()]
    );
    let results = fixture.results();
    assert_eq!(results.len(), 2);
    assert!(
        results
            .iter()
            .all(|(_, outcome, pair)| outcome == "succeeded" && pair == "paired"),
        "both reads still close their own pair: {results:?}"
    );
    assert_eq!(report.tool_executions, 2);
    assert_eq!(report.model_calls, 2);
    fixture.cleanup();
}

/// The switch on: two contiguous read-only calls are in flight together, and both are still
/// recorded — each under its own operation id, with its own `tool_call`/`tool_result` pair.
#[tokio::test(flavor = "multi_thread")]
async fn with_the_switch_on_two_read_only_calls_overlap_and_both_are_recorded() {
    let fixture = Fixture::new(
        "parallel",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![call("probe.a"), call("probe.b")]),
            ScriptedTurn::text("both reads ran"),
        ]),
    );
    let tools = registry(vec![
        Probe::read("probe.a", &fixture.log),
        Probe::read("probe.b", &fixture.log),
    ]);
    let report = fixture.run(tools, true, "read two things at once").await;

    assert_eq!(
        fixture.log(),
        vec![
            "start probe.a",
            "start probe.b",
            "end probe.a",
            "end probe.b"
        ],
        "both reads have to be in flight before either finishes"
    );
    assert_eq!(
        fixture.calls(),
        vec!["probe.a".to_string(), "probe.b".to_string()],
        "each call still writes its own tool_call, in the order the model asked"
    );
    let results = fixture.results();
    assert_eq!(
        results.len(),
        2,
        "each call writes its own tool_result: {results:?}"
    );
    assert!(
        results
            .iter()
            .all(|(_, outcome, pair)| outcome == "succeeded" && pair == "paired"),
        "a concurrent read still records a paired success: {results:?}"
    );
    // Distinct operation ids: two results, two operations, no shared row.
    assert_ne!(
        results[0].0, results[1].0,
        "two calls must not share one operation id: {results:?}"
    );
    assert_eq!(report.tool_executions, 2);
    assert_eq!(report.model_calls, 2);

    // The chain of each call is still in order: its `tool_call` precedes its own result.
    let events = fixture.events();
    for (index, event) in events.iter().enumerate() {
        if event.category == Category::ToolCall {
            let operation = event.identity.operation_id.clone().unwrap_or_default();
            let result_at = events
                .iter()
                .position(|candidate| {
                    candidate.category == Category::ToolResult
                        && candidate.identity.operation_id.as_deref() == Some(operation.as_str())
                })
                .unwrap_or_else(|| panic!("no result for {operation}"));
            assert!(
                result_at > index,
                "{operation} has a result before its own call record"
            );
        }
    }
    fixture.cleanup();
}

/// A failed call does not take its siblings with it: the model asked for both, and only what
/// depended on the failure may be dropped.
#[tokio::test(flavor = "multi_thread")]
async fn one_failed_call_does_not_stop_its_sibling_in_the_same_batch() {
    let fixture = Fixture::new(
        "one-fails",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![call("probe.a"), call("probe.b")]),
            ScriptedTurn::text("one of the reads failed"),
        ]),
    );
    let tools = registry(vec![
        Probe::failing_read("probe.a", &fixture.log),
        Probe::read("probe.b", &fixture.log),
    ]);
    let _report = fixture.run(tools, true, "read two things, one fails").await;

    assert_eq!(
        fixture.log(),
        vec![
            "start probe.a",
            "start probe.b",
            "end probe.a",
            "end probe.b"
        ],
        "the failing call must not stop its sibling from starting or finishing"
    );
    let results = fixture.results();
    assert_eq!(
        results.len(),
        2,
        "both calls report, one failed and one succeeded: {results:?}"
    );
    assert_eq!(results[0].1, "failed", "{results:?}");
    assert_eq!(results[1].1, "succeeded", "{results:?}");
    fixture.cleanup();
}

/// A write never shares a batch: the dispatcher's promise is about reads, and a reply that
/// puts a writer between two reads has three groups, not one.
#[tokio::test(flavor = "multi_thread")]
async fn a_write_never_shares_a_batch_with_a_read() {
    let fixture = Fixture::new(
        "writer",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![call("probe.a"), call("probe.w"), call("probe.b")]),
            ScriptedTurn::text("the write ran between the reads"),
        ]),
    );
    let tools = registry(vec![
        Probe::read("probe.a", &fixture.log),
        Probe::write(
            "probe.w",
            &fixture.log,
            fixture.workspace().join("note.txt"),
        ),
        Probe::read("probe.b", &fixture.log),
    ]);
    fixture.run(tools, true, "read, write, read").await;

    assert_eq!(
        fixture.log(),
        vec![
            "start probe.a",
            "end probe.a",
            "start probe.w",
            "end probe.w",
            "start probe.b",
            "end probe.b"
        ],
        "a writer is dispatched alone, and the read after it starts only once it is done"
    );
    assert_eq!(
        fixture.calls(),
        vec![
            "probe.a".to_string(),
            "probe.w".to_string(),
            "probe.b".to_string()
        ]
    );
    assert_eq!(fixture.results().len(), 3);
    fixture.cleanup();
}

/// The grouping rule itself, without a turn: contiguous read-only calls group, anything else
/// is its own group, and with the switch off every call is its own group.
#[tokio::test(flavor = "multi_thread")]
async fn the_grouping_rule_is_contiguous_and_switch_dependent() {
    let fixture = Fixture::new(
        "grouping",
        Script::new(vec![ScriptedTurn::text("no tools")]),
    );
    let tools = registry(vec![
        Probe::read("probe.a", &fixture.log),
        Probe::write(
            "probe.w",
            &fixture.log,
            fixture.workspace().join("note.txt"),
        ),
    ]);
    let drafts: Vec<pet_kernel::ports::ToolCallDraft> = ["probe.a", "probe.a", "probe.w"]
        .iter()
        .enumerate()
        .map(|(index, name)| pet_kernel::ports::ToolCallDraft {
            call_index: index as u32,
            tool_name: name.to_string(),
            arguments: json!({}),
        })
        .collect();

    let on = LoopConfig {
        parallel_read_only: true,
        ..LoopConfig::default()
    };
    let off = LoopConfig {
        parallel_read_only: false,
        ..LoopConfig::default()
    };
    let groups_on = pet_loop::parallel::dispatch_groups(&on, &tools, &drafts);
    let groups_off = pet_loop::parallel::dispatch_groups(&off, &tools, &drafts);

    assert_eq!(
        groups_on,
        vec![0..2, 2..3],
        "reads group, the writer does not"
    );
    assert_eq!(
        groups_off,
        vec![0..1, 1..2, 2..3],
        "with the switch off every call is dispatched on its own"
    );

    // An unregistered name cannot group either: its refusal is recorded in its own place.
    let unknown: Vec<pet_kernel::ports::ToolCallDraft> = ["probe.missing", "probe.a"]
        .iter()
        .enumerate()
        .map(|(index, name)| pet_kernel::ports::ToolCallDraft {
            call_index: index as u32,
            tool_name: name.to_string(),
            arguments: json!({}),
        })
        .collect();
    assert_eq!(
        pet_loop::parallel::dispatch_groups(&on, &tools, &unknown),
        vec![0..1, 1..2]
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// Production-default batching with real built-in tools (non-sleep overlap)
// ---------------------------------------------------------------------------

use std::collections::BTreeSet;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

const GATE_GUARD_SECS: u64 = 30;
const GATE_RENDEZVOUS_HOLD_MS: u64 = 1_500;

fn gate_call(port: u16) -> ScriptedToolCall {
    ScriptedToolCall {
        name: "test.gate".to_string(),
        arguments: json!({"port": port}),
        delay_ms: None,
    }
}

fn call_arguments_for_operation(fixture: &Fixture, operation_id: &str) -> Value {
    let call = fixture
        .events()
        .into_iter()
        .find(|event| {
            event.category == Category::ToolCall
                && event.identity.operation_id.as_deref() == Some(operation_id)
        })
        .expect("tool_call event for operation");
    let digest = call
        .payload
        .pointer("/argumentsRef/digest")
        .and_then(Value::as_str)
        .expect("argumentsRef digest");
    serde_json::from_slice(&fixture.store.get_blob(digest).expect("arguments blob"))
        .expect("arguments json")
}

struct GateBatchStats {
    active: AtomicUsize,
    max_active: AtomicUsize,
    all_armed_before_release: AtomicBool,
}

struct GateBatchServer {
    ports: Vec<u16>,
    stats: Arc<GateBatchStats>,
    handle: tokio::task::JoinHandle<()>,
}

/// Binds `count` loopback listeners (one per gate call) and holds every connection that
/// writes `armed\n` until either all `count` have arrived or `hold_ms` elapses. No sleep
/// simulates tool work: a gate only returns when the server writes its release byte.
/// When all arrive in time, releases go out in `release_order`, waiting for the previous
/// client to close its socket before releasing the next one.
async fn spawn_gate_batch_server(
    count: usize,
    hold_ms: u64,
    release_order: Vec<usize>,
) -> GateBatchServer {
    let mut listeners = Vec::new();
    let mut ports = Vec::new();
    for _ in 0..count {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind gate listener");
        ports.push(listener.local_addr().expect("local addr").port());
        listeners.push(listener);
    }
    let stats = Arc::new(GateBatchStats {
        active: AtomicUsize::new(0),
        max_active: AtomicUsize::new(0),
        all_armed_before_release: AtomicBool::new(false),
    });
    let (armed_tx, mut armed_rx) =
        tokio::sync::mpsc::unbounded_channel::<(usize, tokio::sync::oneshot::Sender<()>)>();
    let (finished_tx, mut finished_rx) = tokio::sync::mpsc::unbounded_channel::<usize>();

    for (index, listener) in listeners.into_iter().enumerate() {
        let armed_tx = armed_tx.clone();
        let finished_tx = finished_tx.clone();
        let stats = Arc::clone(&stats);
        tokio::spawn(async move {
            let (mut stream, _) =
                tokio::time::timeout(Duration::from_secs(GATE_GUARD_SECS), listener.accept())
                    .await
                    .expect("gate connection arrives before guard")
                    .expect("accept gate");
            let mut head = [0u8; 6];
            tokio::time::timeout(
                Duration::from_secs(GATE_GUARD_SECS),
                stream.read_exact(&mut head),
            )
            .await
            .expect("armed line arrives before guard")
            .expect("read armed line");
            assert_eq!(&head, b"armed\n", "gate announces itself from its body");
            let active_now = stats.active.fetch_add(1, Ordering::SeqCst) + 1;
            stats.max_active.fetch_max(active_now, Ordering::SeqCst);
            let (release_tx, release_rx) = tokio::sync::oneshot::channel();
            armed_tx.send((index, release_tx)).expect("send armed");
            tokio::time::timeout(Duration::from_secs(GATE_GUARD_SECS), release_rx)
                .await
                .expect("release arrives before guard")
                .expect("release channel open");
            stream.write_all(b"1").await.expect("write release byte");
            // A gate drops its socket as `execute` returns, so observing EOF here means
            // this call's tool body has finished and released its connection.
            let mut extra = [0u8; 1];
            let eof = tokio::time::timeout(
                Duration::from_secs(GATE_GUARD_SECS),
                stream.read(&mut extra),
            )
            .await;
            assert!(
                matches!(eof, Ok(Ok(0))),
                "gate closes its socket on completion"
            );
            stats.active.fetch_sub(1, Ordering::SeqCst);
            let _ = finished_tx.send(index);
        });
    }

    let stats_for_server = Arc::clone(&stats);
    let handle = tokio::spawn(async move {
        let mut slots: Vec<Option<tokio::sync::oneshot::Sender<()>>> =
            (0..count).map(|_| None).collect();
        let mut arrived = 0usize;
        let mut all_in_time = true;
        let hold = tokio::time::sleep(Duration::from_millis(hold_ms));
        tokio::pin!(hold);
        while arrived < count {
            tokio::select! {
                _ = &mut hold => {
                    all_in_time = false;
                    break;
                }
                item = armed_rx.recv() => {
                    let Some((index, tx)) = item else {
                        break;
                    };
                    if slots[index].is_none() {
                        slots[index] = Some(tx);
                        arrived += 1;
                    }
                }
            }
        }
        stats_for_server
            .all_armed_before_release
            .store(all_in_time && arrived == count, Ordering::SeqCst);

        let mut finished: BTreeSet<usize> = BTreeSet::new();
        if all_in_time && arrived == count {
            for (position, index) in release_order.iter().copied().enumerate() {
                if let Some(tx) = slots[index].take() {
                    let _ = tx.send(());
                }
                if position + 1 < release_order.len() {
                    let done = tokio::time::timeout(
                        Duration::from_secs(GATE_GUARD_SECS),
                        finished_rx.recv(),
                    )
                    .await
                    .expect("released gate finishes before guard")
                    .expect("finished channel open");
                    finished.insert(done);
                }
            }
        } else {
            for tx in slots.iter_mut().filter_map(Option::take) {
                let _ = tx.send(());
            }
            while arrived < count {
                let item =
                    tokio::time::timeout(Duration::from_secs(GATE_GUARD_SECS), armed_rx.recv())
                        .await
                        .expect("remaining serial gate arrives before guard")
                        .expect("armed channel open");
                let (_, tx) = item;
                let _ = tx.send(());
                arrived += 1;
            }
        }
        while finished.len() < count {
            let done =
                tokio::time::timeout(Duration::from_secs(GATE_GUARD_SECS), finished_rx.recv())
                    .await
                    .expect("all gate sockets close before guard")
                    .expect("finished channel open");
            finished.insert(done);
        }
    });

    GateBatchServer {
        ports,
        stats,
        handle,
    }
}

fn assert_ordered_results_match_calls(fixture: &Fixture) {
    let call_ops: Vec<String> = fixture
        .events()
        .into_iter()
        .filter(|event| event.category == Category::ToolCall)
        .map(|event| event.identity.operation_id.unwrap_or_default())
        .collect();
    let result_ops: Vec<String> = fixture.results().into_iter().map(|r| r.0).collect();
    assert_eq!(
        result_ops, call_ops,
        "results written in reply order by operation id"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn default_config_overlaps_real_gate_tools_and_pairs_out_of_order_completions() {
    let server = spawn_gate_batch_server(2, GATE_RENDEZVOUS_HOLD_MS, vec![1, 0]).await;
    let ports = server.ports.clone();
    let fixture = Fixture::new(
        "default-gate-overlap",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![gate_call(ports[0]), gate_call(ports[1])]),
            ScriptedTurn::text("both gates released"),
        ]),
    );
    let config = fixture.default_config();

    let started = std::time::Instant::now();
    let report = tokio::time::timeout(
        Duration::from_secs(GATE_GUARD_SECS),
        fixture.run_with(
            pet_tools::test_registry(&fixture.workspace()),
            config,
            fixture.control(CancelToken::new()),
            "hold two gates at once",
        ),
    )
    .await
    .expect("turn finishes before guard");
    let elapsed = started.elapsed();
    server.handle.await.expect("gate server drains");

    eprintln!(
        "GATE_EVIDENCE default parallel elapsed_ms={} max_active={} all_armed={} tool_executions={}",
        elapsed.as_millis(),
        server.stats.max_active.load(Ordering::SeqCst),
        server.stats.all_armed_before_release.load(Ordering::SeqCst),
        report.tool_executions
    );
    assert!(
        server.stats.all_armed_before_release.load(Ordering::SeqCst),
        "both real test.gate calls must be inside execute before either is released; elapsed={elapsed:?}"
    );
    assert_eq!(server.stats.max_active.load(Ordering::SeqCst), 2);
    assert_eq!(report.tool_executions, 2);
    assert_eq!(report.model_calls, 2);
    assert_ordered_results_match_calls(&fixture);
    let results = fixture.results();
    assert_eq!(results.len(), 2);
    assert!(
        results
            .iter()
            .all(|(_, outcome, pair)| outcome == "succeeded" && pair == "paired"),
        "both gate results are paired successes: {results:?}"
    );
    let ports_in_result_order: Vec<u64> = results
        .iter()
        .map(|(operation_id, _, _)| {
            call_arguments_for_operation(&fixture, operation_id)["port"]
                .as_u64()
                .expect("port argument")
        })
        .collect();
    assert_eq!(
        ports_in_result_order,
        vec![u64::from(ports[0]), u64::from(ports[1])],
        "call 1 finished before call 0, but each result stays under its own operation id"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn explicit_switch_off_keeps_real_gate_tools_serial_with_old_result_order() {
    let server = spawn_gate_batch_server(2, GATE_RENDEZVOUS_HOLD_MS, vec![0, 1]).await;
    let ports = server.ports.clone();
    let fixture = Fixture::new(
        "explicit-off-gates",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![gate_call(ports[0]), gate_call(ports[1])]),
            ScriptedTurn::text("both gates released serially"),
        ]),
    );
    let mut config = fixture.default_config();
    config.parallel_read_only = false;
    let started = std::time::Instant::now();
    let report = tokio::time::timeout(
        Duration::from_secs(GATE_GUARD_SECS),
        fixture.run_with(
            pet_tools::test_registry(&fixture.workspace()),
            config,
            fixture.control(CancelToken::new()),
            "hold two gates one after another",
        ),
    )
    .await
    .expect("turn finishes before guard");
    let elapsed = started.elapsed();
    server.handle.await.expect("gate server drains");

    eprintln!(
        "GATE_EVIDENCE switch-off serial elapsed_ms={} max_active={} all_armed={} tool_executions={}",
        elapsed.as_millis(),
        server.stats.max_active.load(Ordering::SeqCst),
        server.stats.all_armed_before_release.load(Ordering::SeqCst),
        report.tool_executions
    );
    assert!(!server.stats.all_armed_before_release.load(Ordering::SeqCst));
    assert_eq!(server.stats.max_active.load(Ordering::SeqCst), 1);
    assert_ordered_results_match_calls(&fixture);
    assert!(fixture
        .results()
        .iter()
        .all(|(_, outcome, pair)| outcome == "succeeded" && pair == "paired"));
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn default_config_read_write_read_keeps_write_barrier_with_builtin_fs_tools() {
    let fixture = Fixture::new(
        "default-write-barrier-live",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![
                ScriptedToolCall {
                    name: "fs.read".to_string(),
                    arguments: json!({"path": "barrier.txt"}),
                    delay_ms: None,
                },
                ScriptedToolCall {
                    name: "fs.write".to_string(),
                    arguments: json!({"path": "barrier.txt", "content": "beta\n"}),
                    delay_ms: None,
                },
                ScriptedToolCall {
                    name: "fs.read".to_string(),
                    arguments: json!({"path": "barrier.txt"}),
                    delay_ms: None,
                },
            ]),
            ScriptedTurn::text("read, wrote, read again"),
        ]),
    );
    let file = fixture.workspace().join("barrier.txt");
    std::fs::write(&file, "alpha\n").expect("seed live file");
    let report = tokio::time::timeout(
        Duration::from_secs(GATE_GUARD_SECS),
        fixture.run_with(
            pet_tools::registry(&fixture.workspace()),
            fixture.default_config(),
            fixture.control(CancelToken::new()),
            "read, write, read",
        ),
    )
    .await
    .expect("barrier turn finishes before guard");
    assert_eq!(report.tool_executions, 3);
    assert_ordered_results_match_calls(&fixture);
    let results = fixture.results();
    assert_eq!(results.len(), 3);
    assert!(
        results
            .iter()
            .all(|(_, outcome, pair)| outcome == "succeeded" && pair == "paired"),
        "{results:?}"
    );
    let tool_names = fixture.calls();
    assert_eq!(tool_names, vec!["fs.read", "fs.write", "fs.read"]);
    let raw_results: Vec<Value> = fixture
        .events()
        .into_iter()
        .filter(|event| event.category == Category::ToolResult)
        .map(|event| event.payload)
        .collect();
    let first_text = String::from_utf8(
        fixture
            .store
            .get_blob(
                raw_results[0]
                    .pointer("/outputRef/digest")
                    .and_then(Value::as_str)
                    .expect("first blob"),
            )
            .expect("first bytes"),
    )
    .expect("utf8");
    let third_text = String::from_utf8(
        fixture
            .store
            .get_blob(
                raw_results[2]
                    .pointer("/outputRef/digest")
                    .and_then(Value::as_str)
                    .expect("third blob"),
            )
            .expect("third bytes"),
    )
    .expect("utf8");
    assert!(
        first_text.contains("alpha") && !first_text.contains("beta"),
        "first read saw pre-write bytes: {first_text}"
    );
    assert!(
        third_text.contains("beta") && !third_text.contains("alpha"),
        "second read saw post-write bytes: {third_text}"
    );
    assert_eq!(
        std::fs::read_to_string(&file).expect("final file"),
        "beta\n"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn default_config_one_failing_real_gate_does_not_cancel_overlapping_sibling() {
    let listener_a = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind a");
    let listener_b = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("bind b");
    let port_a = listener_a.local_addr().expect("addr a").port();
    let port_b = listener_b.local_addr().expect("addr b").port();
    let (armed_a_tx, armed_a_rx) = tokio::sync::oneshot::channel::<()>();
    let (armed_b_tx, armed_b_rx) = tokio::sync::oneshot::channel::<()>();
    let (close_tx, close_rx) = tokio::sync::watch::channel(false);

    let mut close_a = close_rx.clone();
    let server_a = tokio::spawn(async move {
        let (mut stream, _) = listener_a.accept().await.expect("accept a");
        let mut head = [0u8; 6];
        stream.read_exact(&mut head).await.expect("read armed a");
        assert_eq!(&head, b"armed\n");
        let _ = armed_a_tx.send(());
        tokio::time::timeout(
            Duration::from_secs(GATE_GUARD_SECS),
            close_a.wait_for(|value| *value),
        )
        .await
        .expect("close signal a before guard")
        .expect("close channel a open");
        drop(stream);
    });
    let mut close_b = close_rx;
    let server_b = tokio::spawn(async move {
        let (mut stream, _) = listener_b.accept().await.expect("accept b");
        let mut head = [0u8; 6];
        stream.read_exact(&mut head).await.expect("read armed b");
        assert_eq!(&head, b"armed\n");
        let _ = armed_b_tx.send(());
        tokio::time::timeout(
            Duration::from_secs(GATE_GUARD_SECS),
            close_b.wait_for(|value| *value),
        )
        .await
        .expect("close signal b before guard")
        .expect("close channel b open");
        stream.write_all(b"1").await.expect("release b");
        let mut extra = [0u8; 1];
        let _ = tokio::time::timeout(
            Duration::from_secs(GATE_GUARD_SECS),
            stream.read(&mut extra),
        )
        .await;
    });

    let fixture = Fixture::new(
        "default-one-fails",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![gate_call(port_a), gate_call(port_b)]),
            ScriptedTurn::text("one gate failed, sibling survived"),
        ]),
    );
    let runner = fixture.runner(
        pet_tools::test_registry(&fixture.workspace()),
        fixture.default_config(),
    );
    let request = fixture.request("run two gates, close one endpoint");
    let control = fixture.control(CancelToken::new());
    let running = tokio::spawn(async move { runner.run_turn(request, control).await });

    tokio::time::timeout(Duration::from_secs(GATE_GUARD_SECS), async {
        let _ = armed_a_rx.await;
        let _ = armed_b_rx.await;
    })
    .await
    .expect("both real gates are inside execute at the same time before either fails");
    eprintln!("GATE_EVIDENCE failure-isolation both_armed_before_close=true");
    close_tx.send(true).expect("send close signal");

    let report = tokio::time::timeout(Duration::from_secs(GATE_GUARD_SECS), running)
        .await
        .expect("turn finishes before guard")
        .expect("turn task joins")
        .expect("turn runs");
    server_a.await.expect("server a joins");
    server_b.await.expect("server b joins");

    assert_eq!(report.tool_executions, 2);
    assert_eq!(
        report.model_calls, 2,
        "turn continues to the next model round after one failure"
    );
    assert!(report.execution_quiescent);
    assert_ordered_results_match_calls(&fixture);
    let results = fixture.results();
    assert_eq!(results.len(), 2);
    assert_ne!(
        results[0].1, "succeeded",
        "first gate endpoint closed on it: {results:?}"
    );
    assert_eq!(
        results[1].1, "succeeded",
        "sibling gate still released and succeeded: {results:?}"
    );
    let ports_in_result_order: Vec<u64> = results
        .iter()
        .map(|(operation_id, _, _)| {
            call_arguments_for_operation(&fixture, operation_id)["port"]
                .as_u64()
                .expect("port argument")
        })
        .collect();
    assert_eq!(
        ports_in_result_order,
        vec![u64::from(port_a), u64::from(port_b)]
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn default_config_cancel_during_parallel_real_gates_reaps_all_siblings() {
    let mut ports = Vec::new();
    let mut listeners = Vec::new();
    for _ in 0..2 {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind");
        ports.push(listener.local_addr().expect("addr").port());
        listeners.push(listener);
    }
    let (armed_tx, mut armed_rx) = tokio::sync::mpsc::unbounded_channel::<usize>();
    let mut server_tasks = Vec::new();
    for (index, listener) in listeners.into_iter().enumerate() {
        let armed_tx = armed_tx.clone();
        server_tasks.push(tokio::spawn(async move {
            let (mut stream, _) = listener.accept().await.expect("accept gate");
            let mut head = [0u8; 6];
            tokio::time::timeout(
                Duration::from_secs(GATE_GUARD_SECS),
                stream.read_exact(&mut head),
            )
            .await
            .expect("armed before guard")
            .expect("read armed");
            assert_eq!(&head, b"armed\n");
            armed_tx.send(index).expect("send armed");
            // Never write a release byte: EOF here proves the tool dropped its own socket on cancel.
            let mut extra = [0u8; 1];
            let eof = tokio::time::timeout(
                Duration::from_secs(GATE_GUARD_SECS),
                stream.read(&mut extra),
            )
            .await;
            matches!(eof, Ok(Ok(0)))
        }));
    }

    let fixture = Fixture::new(
        "default-cancel-gates",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![gate_call(ports[0]), gate_call(ports[1])]),
            ScriptedTurn::text("must not be requested after cancel"),
        ]),
    );
    let cancel = CancelToken::new();
    let runner = fixture.runner(
        pet_tools::test_registry(&fixture.workspace()),
        fixture.default_config(),
    );
    let request = fixture.request("hold two gates and cancel");
    let control = fixture.control(cancel.clone());
    let started = std::time::Instant::now();
    let running = tokio::spawn(async move { runner.run_turn(request, control).await });

    tokio::time::timeout(Duration::from_secs(GATE_GUARD_SECS), async {
        for _ in 0..2 {
            armed_rx.recv().await.expect("gate armed");
        }
    })
    .await
    .expect("both gates armed concurrently before cancel");
    cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());

    let report = tokio::time::timeout(Duration::from_secs(GATE_GUARD_SECS), running)
        .await
        .expect("cancelled turn finishes before guard")
        .expect("turn task joins")
        .expect("turn runs");
    let cancel_elapsed = started.elapsed();
    let mut all_closed_by_tool = true;
    for task in server_tasks {
        all_closed_by_tool &= task.await.expect("server task joins");
    }
    eprintln!(
        "GATE_EVIDENCE cancel elapsed_ms={} all_sockets_closed_by_tools={all_closed_by_tool} tool_executions={}",
        cancel_elapsed.as_millis(),
        report.tool_executions
    );

    assert!(
        all_closed_by_tool,
        "cancel closes every overlapping gate's connection without server release"
    );
    assert_eq!(
        report.terminal_state,
        pet_kernel::event::TerminalState::Cancelled
    );
    assert_eq!(report.exit_code, 4);
    assert_eq!(report.model_calls, 1);
    assert!(report.execution_quiescent);
    assert_ordered_results_match_calls(&fixture);
    let results = fixture.results();
    assert_eq!(results.len(), 2);
    assert!(
        results
            .iter()
            .all(|(_, outcome, pair)| outcome == "cancelled_quiescent" && pair == "paired"),
        "{results:?}"
    );
    fixture.cleanup();
}

struct StubRespondControl;

impl pet_tools::tasks::TaskRespondControl for StubRespondControl {
    fn respond(
        &self,
        _call: pet_tools::tasks::TaskRespondCall,
    ) -> Result<pet_tools::tasks::TaskRespondReply, String> {
        Err("grouping test does not execute task.respond".to_string())
    }
}

#[test]
fn unsafe_declarations_are_excluded_from_batching_even_with_switch_on() {
    let fixture = Fixture::new(
        "grouping-exclusions",
        Script::new(vec![ScriptedTurn::text("x")]),
    );
    let mut tools = pet_tools::registry(&fixture.workspace());
    tools.register(Arc::new(pet_tools::tasks::TaskRespond::new(Arc::new(
        StubRespondControl,
    ))));

    // Both tools currently declare read_only && concurrent_safe, which is why batchable()
    // must filter them explicitly until their declarations match their implementations.
    assert!(tools.get("task.respond").unwrap().descriptor().read_only);
    assert!(
        tools
            .get("task.respond")
            .unwrap()
            .descriptor()
            .concurrent_safe
    );
    assert!(tools.get("doc.read").unwrap().descriptor().read_only);
    assert!(tools.get("doc.read").unwrap().descriptor().concurrent_safe);

    let names = [
        "fs.read",
        "fs.read",
        "task.respond",
        "fs.read",
        "fs.read",
        "doc.read",
        "fs.read",
    ];
    let drafts: Vec<pet_kernel::ports::ToolCallDraft> = names
        .iter()
        .enumerate()
        .map(|(index, name)| pet_kernel::ports::ToolCallDraft {
            call_index: index as u32,
            tool_name: (*name).to_string(),
            arguments: json!({}),
        })
        .collect();
    let config = LoopConfig {
        parallel_read_only: true,
        ..LoopConfig::default()
    };
    assert_eq!(
        pet_loop::parallel::dispatch_groups(&config, &tools, &drafts),
        vec![0..2, 2..3, 3..5, 5..6, 6..7],
        "task.respond and doc.read break groups and never share a batch with neighbours"
    );
    fixture.cleanup();
}

#[test]
fn production_harness_config_enables_parallel_read_only_and_explicit_off_survives() {
    assert!(LoopConfig::default().parallel_read_only);
    let fixture_root = temp_root("production-harness-config");
    let mut harness_config = pet_harness::HarnessConfig::new(
        fixture_root.join("store-root"),
        fixture_root.join("workspace"),
    );
    assert!(harness_config.loop_config.parallel_read_only);
    assert!(pet_harness::loop_config_for(&harness_config).parallel_read_only);

    harness_config.loop_config.parallel_read_only = false;
    assert!(!pet_harness::loop_config_for(&harness_config).parallel_read_only);
    let _ = std::fs::remove_dir_all(&fixture_root);
}
