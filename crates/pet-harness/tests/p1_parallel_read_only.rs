//! P1-9: one reply's read-only calls may be dispatched together.
//!
//! `ToolDescriptor::concurrent_safe` was written into every `tool_call` record and read by
//! nobody: the loop dispatched a reply's calls strictly one after another, so the declaration
//! was a promise no dispatcher kept. This file pins the three facts that make it live:
//!
//! * with `LoopConfig::parallel_read_only` at its default (`false`) the dispatch is
//!   **exactly** the serial one — call A starts and finishes before call B starts, which is
//!   the byte-for-byte behaviour that existed before the switch;
//! * with the switch on, a contiguous run of `read_only && concurrent_safe` calls is really in
//!   flight at the same time (both start before either ends) and **each** still writes its
//!   own `tool_call` and its own `tool_result`, paired under its own operation id;
//! * a tool that can change the workspace never shares a batch, whatever the switch says.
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
        let config = LoopConfig {
            provider_id: self.provider.script().provider_id.clone(),
            model_id: self.provider.script().model_id.clone(),
            // An attended turn: the probes ask nothing and write nothing, but the policy
            // still asks before running a tool it was not told about, and a turn nobody can
            // answer refuses. The approvals below are what the broker answers with.
            interactive: true,
            ui_available: true,
            mode: pet_kernel::ports::PermissionMode::Interactive,
            parallel_read_only,
            ..LoopConfig::default()
        };
        let runner = TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            tools,
            PolicyConfig::for_workspace(&display(&self.workspace()), 1)
                .journal_root(&display(&self.root.join("store"))),
            Arc::new(ProcessVerifier::new()),
            config,
        );
        let request = TurnRequest {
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
        };
        let control = TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(pet_loop::NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        };
        runner.run_turn(request, control).await.expect("turn runs")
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

/// The default is the behaviour that existed before the switch: one call at a time, in the
/// order the model asked for them.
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
    let off = LoopConfig::default();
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
