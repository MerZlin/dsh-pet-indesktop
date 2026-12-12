//! D4.5-A6: the `cancel_resolution` document a cancelled turn must leave behind.
//!
//! The adjudication (`evidence/45/D4.5-A6-PARTIAL-FACTS-2026-11-14.md`) pins the
//! shape: a turn that is cancelled records `partialFacts` built **only** from
//! operations that are `committed_before_cancel` *and* `succeeded` *and* carry a
//! verifiable result digest, one fact per operation as
//! `operation:<operationId>:succeeded:<resultDigest>`; the digest is
//! `payload_digest({turnId, partialFacts})` (C7 canonical, never the blob bytes'
//! digest); the ref is `null` for the empty set and the canonical compact JSON
//! array otherwise; and `toolResolutions` covers every dispatched operation exactly
//! once, ordered by `operationId`.
//!
//! Why the assertions read the durable event stream instead of the report: a fact is
//! only worth anything if the record it names is durable, and since the收尾 ruling the
//! record *is* the `cancel_resolution` event — the same object a `serve` client reads
//! (`serve_cancel_resolution.rs` proves that side). These tests therefore fail on a
//! record that was built in memory and never written, and the recomputation below is
//! done from the durable `tool_result` rows rather than from the record's own numbers.
//!
//! Three timing cases, each with a real barrier instead of a fixed sleep (a `Notify`
//! the tool fires when it has started, and one the test fires when the tool may
//! return):
//!
//! - `a_tool_that_cannot_be_interrupted_keeps_the_branch_lease`;
//! - `an_owner_that_is_being_destroyed_cannot_attest_quiescence` (logical seal
//!   without physical proof);
//! - `a_tool_that_stopped_leaves_an_unknown_effect_without_a_running_process`
//!   (quiescent, effect unknown).
//!
//! Plus one case that is not about one tool at all: a reply that asks for two calls and
//! is stopped between them (`a_stop_between_two_calls_records_the_one_that_never_started`).
//!
//! No test here uses `try_wait` on a process to stand in for quiescence: the
//! attestation under test is the per-tool resolution, `executionQuiescent` and
//! `quiescenceAttested`, which is what the contract rests on.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};
use tokio::sync::Notify;

use pet_kernel::canonical::{canonicalize, payload_digest, sha256_digest};
use pet_kernel::event::{
    Category, EffectClass, ErrorClass, EventEnvelope, Outcome, RiskLevel, TargetKind,
    TerminalState, VersionState,
};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, PermissionMode, PreparedCall, RecheckOutcome, TargetObservation,
    Tool, ToolContext, ToolDescriptor, ToolError, ToolExecution, ToolRegistry,
};
use pet_kernel::{CancelToken, DedupKey, Identity, ToolTarget};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnReport, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

const SESSION: &str = "session:cancel-resolution";
const BRANCH: &str = "branch:main";

// ---------------------------------------------------------------------------
// A tool whose result and interruptibility the test states
// ---------------------------------------------------------------------------

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum ProbeStep {
    /// Returns a committed success at once.
    Succeed,
    /// Signals that it started, waits for the test's release, then returns a
    /// committed success. This is the tool whose result is durable *after* the
    /// cancel was requested, which the facts rule has to name correctly.
    SucceedAfterBarrier,
    /// Signals that it started, waits for the release, then returns a committed
    /// failure. Used to prove a failure is never a fact.
    FailAfterBarrier,
    /// Signals that it started, waits for the release, then reports that it finished
    /// without the turn committing its result.
    UnknownQuiescent,
    /// Signals that it started, waits for the release, then reports an unknown result
    /// while saying nobody proved its process stopped.
    UnknownUncooperative,
}

impl ProbeStep {
    fn waits_for_release(self) -> bool {
        !matches!(self, ProbeStep::Succeed)
    }
}

struct Probe {
    steps: Vec<ProbeStep>,
    calls: AtomicU64,
    started: Arc<Notify>,
    release: Arc<Notify>,
}

impl Probe {
    fn new(steps: Vec<ProbeStep>) -> Arc<Probe> {
        Arc::new(Probe {
            steps,
            calls: AtomicU64::new(0),
            started: Arc::new(Notify::new()),
            release: Arc::new(Notify::new()),
        })
    }
}

fn unknown(detail: &str, quiescent: bool) -> ToolExecution {
    ToolExecution {
        outcome: Outcome::OutcomeUnknown,
        summary: detail.to_string(),
        output: None,
        output_digest: None,
        exit_code: None,
        error_class: Some(ErrorClass::Cancelled),
        truncated: false,
        execution_quiescent: quiescent,
        side_effect_started: true,
        details: None,
    }
}

impl Tool for Probe {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "test.cancelprobe".to_string(),
            implementation_version: "1".to_string(),
            effect_class: EffectClass::Execute,
            risk_level: RiskLevel::Medium,
            read_only: false,
            concurrent_safe: false,
            timeout_ms: 60_000,
            max_output_bytes: 1_024,
            approval_requirement: ApprovalRequirement::None,
            description: "a side-effecting probe whose result the test states".to_string(),
            parameters: json!({"type": "object", "properties": {}}),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let operation_id = ctx
            .identity
            .operation_id
            .clone()
            .ok_or_else(|| ToolError::internal("no operation id"))?;
        Ok(PreparedCall {
            question: None,
            operation_id,
            tool_name: "test.cancelprobe".to_string(),
            tool_implementation_version: "1".to_string(),
            arguments: arguments.clone(),
            arguments_digest: payload_digest(arguments).expect("argument digest"),
            target: ToolTarget {
                target_kind: TargetKind::Unknown,
                normalized_target: Some("cancelprobe".to_string()),
                version_state: Some(VersionState::Unknown),
                target_version: None,
            },
            observation: Some(TargetObservation {
                normalized: "cancelprobe".to_string(),
                target_kind: TargetKind::Unknown,
                version_state: VersionState::Unknown,
                version: None,
                object_identity: Some("cancelprobe".to_string()),
            }),
            exec: None,
        })
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        Ok(RecheckOutcome {
            matched: true,
            mismatch_class: None,
            observed_version: None,
        })
    }

    fn execute<'a>(
        &'a self,
        _prepared: &'a PreparedCall,
        _ctx: ToolContext,
        _cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            let index = self.calls.fetch_add(1, Ordering::SeqCst) as usize;
            let step = self.steps.get(index).copied().unwrap_or(ProbeStep::Succeed);
            if step.waits_for_release() {
                // A real barrier: the test learns the tool has started, cancels, then
                // lets it return. Nothing here waits on a clock.
                self.started.notify_one();
                self.release.notified().await;
            }
            match step {
                ProbeStep::Succeed | ProbeStep::SucceedAfterBarrier => {
                    ToolExecution::succeeded("probe finished", b"probe-ok".to_vec())
                }
                ProbeStep::FailAfterBarrier => ToolExecution {
                    outcome: Outcome::Failed,
                    summary: "probe refused".to_string(),
                    output: None,
                    output_digest: None,
                    exit_code: Some(1),
                    error_class: Some(ErrorClass::ExternalError),
                    truncated: false,
                    execution_quiescent: true,
                    side_effect_started: true,
                    details: None,
                },
                ProbeStep::UnknownQuiescent => {
                    unknown("the probe finished, but its result was not committed", true)
                }
                ProbeStep::UnknownUncooperative => {
                    unknown("the probe could not be interrupted", false)
                }
            }
        })
    }
}

// ---------------------------------------------------------------------------
// Fixture
// ---------------------------------------------------------------------------

struct Layout {
    root: PathBuf,
    workspace: PathBuf,
}

impl Layout {
    fn new(label: &str) -> Layout {
        let root = std::env::temp_dir().join(format!(
            "pet-cancel-resolution-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        Layout { root, workspace }
    }
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn identity(epoch: u64) -> Identity {
    Identity::new(
        "profile:test",
        "instance:cancel-resolution",
        epoch,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
}

fn tool_use_turn(calls: Vec<ScriptedToolCall>) -> ScriptedTurn {
    ScriptedTurn {
        text: String::new(),
        reasoning: String::new(),
        tool_calls: calls,
        finish_reason: Some("tool_use".to_string()),
        delay_ms: None,
        chunk_chars: None,
        chunk_delay_ms: None,
        input_tokens: Some(10),
        output_tokens: Some(5),
        fail: None,
        fail_class: None,
    }
}

fn probe_call(step: u32) -> ScriptedToolCall {
    ScriptedToolCall {
        name: "test.cancelprobe".to_string(),
        arguments: json!({"step": step}),
        delay_ms: None,
    }
}

struct Fixture {
    layout: Layout,
    store: Store,
    provider: Arc<ScriptedProvider>,
    epoch: u64,
}

impl Fixture {
    fn new(label: &str, turns: Vec<ScriptedTurn>) -> Fixture {
        let layout = Layout::new(label);
        let store = Store::open(StoreOptions::new(
            layout.root.join("store"),
            "profile:test",
            "instance:cancel-resolution",
            1,
        ))
        .expect("store opens");
        Fixture {
            layout,
            store,
            provider: Arc::new(ScriptedProvider::new(Script::new(turns))),
            epoch: 1,
        }
    }

    fn cleanup(self) {
        let Fixture { layout, store, .. } = self;
        drop(store);
        let _ = std::fs::remove_dir_all(&layout.root);
    }

    fn runner(&self, registry: ToolRegistry) -> TurnRunner {
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            registry,
            PolicyConfig::for_workspace(&display(&self.layout.workspace), 1)
                .journal_root(&display(&self.layout.root.join("store"))),
            Arc::new(ProcessVerifier::new()),
            LoopConfig {
                provider_id: self.provider.script().provider_id.clone(),
                model_id: self.provider.script().model_id.clone(),
                mode: PermissionMode::Interactive,
                interactive: true,
                ui_available: true,
                ..LoopConfig::default()
            },
        )
    }

    fn registry(&self, probe: Arc<Probe>) -> ToolRegistry {
        let mut registry = pet_tools::registry(&self.layout.workspace);
        registry.register(probe);
        registry
    }

    fn control(&self, cancel: CancelToken) -> TurnControl {
        TurnControl {
            cancel,
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    fn request(&self, submission: &str, text: &str) -> TurnRequest {
        let mut argv: Vec<String> = if cfg!(windows) {
            ["cmd", "/c", "exit 0"]
                .iter()
                .map(|s| s.to_string())
                .collect()
        } else {
            ["sh", "-c", "exit 0"]
                .iter()
                .map(|s| s.to_string())
                .collect()
        };
        let payload = json!({
            "text": text,
            "verification": {
                "command": argv,
                "cwd": display(&self.layout.workspace),
                "expectExitCode": 0,
            },
        });
        let turn_id = format!("turn:{}", submission.replace(':', "-"));
        let turn_identity = identity(self.epoch).with_turn(&turn_id);
        let dedup = DedupKey::from_identity(&turn_identity, submission);
        let receipt = match self
            .store
            .accept_submission(
                &dedup,
                &payload,
                &format!("receipt:{}", submission.replace(':', "-")),
                None,
            )
            .expect("accept")
        {
            pet_kernel::AcceptOutcome::New(receipt)
            | pet_kernel::AcceptOutcome::Duplicate(receipt) => receipt,
            pet_kernel::AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        };
        TurnRequest {
            identity: turn_identity,
            submission_id: submission.to_string(),
            receipt,
            payload_digest: payload_digest(&payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: text.to_string(),
            attachments: Vec::new(),
            verification: Some(pet_kernel::VerifySpec {
                mode: pet_kernel::VerifyMode::Command,
                command: std::mem::take(&mut argv),
                cwd: self.layout.workspace.clone(),
                expect_exit_code: 0,
                expect_file: None,
                expect_digest: None,
                artifacts: Vec::new(),
            }),
        }
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.store
            .read_all_events(SESSION, BRANCH)
            .expect("read events")
    }
}

/// The `cancel_resolution` record a turn published, as the event that carries it plus
/// the 19-field object it published.
///
/// The record lives in the durable event stream and nowhere else (D4.5-A6 final ruling
/// §2): a test that found a second copy elsewhere would be testing a record the client
/// cannot read.
fn cancel_resolutions(fixture: &Fixture) -> Vec<(EventEnvelope, Value)> {
    fixture
        .events()
        .into_iter()
        .filter(|event| event.category == Category::CancelResolution)
        .map(|event| {
            let payload = event.payload.clone();
            (event, payload)
        })
        .collect()
}

fn only_cancel_resolution(fixture: &Fixture) -> (EventEnvelope, Value) {
    let documents = cancel_resolutions(fixture);
    assert_eq!(
        documents.len(),
        1,
        "a cancelled turn publishes exactly one cancel_resolution; found {}",
        documents.len()
    );
    documents.into_iter().next().expect("one document")
}

// ---------------------------------------------------------------------------
// Independent recomputation from the durable records
// ---------------------------------------------------------------------------

fn result_digest(event: &EventEnvelope) -> String {
    payload_digest(&event.payload).expect("payload digest")
}

/// Operations the durable log says reached `committed`.
fn committed_operations(events: &[EventEnvelope]) -> Vec<String> {
    let mut out: Vec<String> = events
        .iter()
        .filter(|event| event.category == Category::OperationTransition)
        .filter(|event| event.payload["toState"] == json!("committed"))
        .filter_map(|event| event.payload["operationId"].as_str().map(str::to_string))
        .collect();
    out.sort();
    out.dedup();
    out
}

/// The facts the resolution must contain, recomputed from the durable rows only: a
/// committed operation whose committed result is `succeeded`, named as
/// `operation:<id>:succeeded:<payload digest of that result record>`.
fn facts_from_durable_records(events: &[EventEnvelope]) -> Vec<String> {
    let committed = committed_operations(events);
    let mut facts: Vec<String> = events
        .iter()
        .filter(|event| event.category == Category::ToolResult)
        .filter(|event| event.payload["outcome"] == json!("succeeded"))
        .filter_map(|event| {
            let operation = event.payload["operationId"].as_str()?;
            if !committed.iter().any(|id| id == operation) {
                return None;
            }
            Some(format!(
                "operation:{operation}:succeeded:{}",
                result_digest(event)
            ))
        })
        .collect();
    facts.sort();
    facts.dedup();
    facts
}

fn fact_strings(cancel: &Value) -> Vec<String> {
    cancel["partialFacts"]
        .as_array()
        .expect("partialFacts array")
        .iter()
        .map(|fact| fact.as_str().expect("fact string").to_string())
        .collect()
}

fn resolutions(cancel: &Value) -> Vec<Value> {
    cancel["toolResolutions"]
        .as_array()
        .expect("toolResolutions array")
        .clone()
}

fn turn_id_of(event: &EventEnvelope) -> String {
    event.identity.turn_id.clone().unwrap_or_default()
}

/// The record the wire carries, wrapped the way the lifecycle document is shaped so the
/// contract's own schema can judge it: identity and time come from the envelope.
fn record_document(event: &EventEnvelope, cancel: &Value) -> Value {
    json!({
        "recordKind": "cancel_resolution",
        "schemaVersion": "g1-turn-lifecycle-v1",
        "recordId": format!("cancel:{}", turn_id_of(event).replace(':', "-")),
        "turnId": turn_id_of(event),
        "identity": serde_json::to_value(event.identity.clone()).expect("identity"),
        "recordedAt": event.recorded_at.clone(),
        "cancel": cancel.clone(),
    })
}

fn terminal_event(events: &[EventEnvelope]) -> &EventEnvelope {
    events
        .iter()
        .find(|event| event.category == Category::TurnTerminal)
        .unwrap_or_else(|| panic!("the turn has no terminal record"))
}

fn cancelled_report(report: TurnReport) -> TurnReport {
    assert_eq!(
        report.terminal_state,
        TerminalState::Cancelled,
        "the turn must end cancelled, got {:?} ({:?})",
        report.terminal_state,
        report.reason_codes
    );
    report
}

async fn join_cancelled(
    handle: tokio::task::JoinHandle<Result<TurnReport, pet_loop::LoopError>>,
) -> TurnReport {
    cancelled_report(
        tokio::time::timeout(Duration::from_secs(120), handle)
            .await
            .expect("the cancelled turn settles")
            .expect("the turn task joins")
            .expect("the turn returns a report"),
    )
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

/// One turn, one tool call, cancelled while that tool is running and cannot be
/// interrupted. The resolution must say exactly that: the operation started, nobody
/// proved it stopped, its effect is unknown, reconcile is required and the branch
/// lease was **not** released.
#[tokio::test(flavor = "multi_thread")]
async fn a_tool_that_cannot_be_interrupted_keeps_the_branch_lease() {
    let fixture = Fixture::new("uncooperative", vec![tool_use_turn(vec![probe_call(1)])]);
    let probe = Probe::new(vec![ProbeStep::UnknownUncooperative]);
    let cancel = CancelToken::new();
    let runner = fixture.runner(fixture.registry(probe.clone()));
    let request = fixture.request("submission:uncooperative", "do the thing");
    let control = fixture.control(cancel.clone());
    let handle = tokio::spawn(async move { runner.run_turn(request, control).await });

    // Barrier: the tool has entered `execute`. Nothing sleeps — the test waits for the
    // tool's own signal, then the human stops the turn.
    probe.started.notified().await;
    let requested_at = pet_kernel::time::now_rfc3339_millis();
    assert!(
        cancel.cancel("user_stop", &requested_at),
        "the first cancel request owns the reason"
    );
    probe.release.notify_one();

    let report = join_cancelled(handle).await;
    assert!(
        !report.execution_quiescent,
        "an uncooperative tool is not attested stopped, so the turn cannot claim quiescence"
    );
    assert!(
        report.side_effect_unknown,
        "an unknown result keeps the turn's side-effect flag set"
    );

    let (record_event, cancel) = only_cancel_resolution(&fixture);
    let record = &cancel;
    assert_eq!(record["cancelReason"], json!("user_stop"));
    assert_eq!(record["requestedBy"], json!("user"));
    assert_eq!(
        record["quiescenceAttested"],
        json!(true),
        "the owner that writes the record is alive and attests what it knows"
    );
    assert_eq!(record["executionQuiescent"], json!(false));
    assert_eq!(record["sideEffectUnknown"], json!(true));
    assert_eq!(record["logicalResultSettled"], json!(true));
    assert_eq!(record["reconcileOwner"], json!("current_process"));
    assert_eq!(record["modelCallsAfterCancel"], json!(0));
    assert_eq!(record["finalizationAttemptsAfterCancel"], json!(0));
    assert_eq!(record["summaryKind"], json!("deterministic_no_model"));
    assert_eq!(
        report.model_calls, 1,
        "a cancel may not add a model call; the scripted turn was used once"
    );

    let all = resolutions(&cancel);
    assert_eq!(all.len(), 1, "one dispatched operation, one resolution");
    let resolution = &all[0];
    assert_eq!(resolution["toolState"], json!("started_uncooperative"));
    assert_eq!(resolution["outcome"], json!("outcome_unknown"));
    assert_eq!(resolution["effectClass"], json!("execute"));
    assert_eq!(resolution["toolName"], json!("test.cancelprobe"));
    assert_eq!(
        resolution["executionQuiescent"],
        json!(false),
        "nobody proved the process stopped"
    );
    assert_eq!(
        resolution["leaseReleased"],
        json!(false),
        "the conflicting branch lease stays held"
    );
    assert_eq!(resolution["sideEffectUnknown"], json!(true));
    assert_eq!(resolution["reconcileRequired"], json!(true));
    assert_eq!(resolution["lateResultPolicy"], json!("audit_only"));
    assert_eq!(resolution["syntheticResult"], json!(false));
    assert_eq!(resolution["quiescentAt"], Value::Null);

    // Facts: an unknown, uncommitted result is not a fact.
    assert!(
        fact_strings(&cancel).is_empty(),
        "no committed successful result exists, so partialFacts must be empty"
    );
    assert_eq!(
        record["partialResultsRef"],
        Value::Null,
        "the empty set has no blob"
    );

    // Ordering: accepted <= terminal <= quiescence evidence. The request time is the
    // token's own; the terminal is durable before the resolution that attests.
    let events = fixture.events();
    let terminal = terminal_event(&events);
    assert_eq!(record["requestedAt"], json!(requested_at));
    assert!(
        requested_at.as_str() <= terminal.recorded_at.as_str(),
        "the cancel is accepted before the terminal: {requested_at} vs {}",
        terminal.recorded_at
    );
    assert_eq!(
        terminal.payload["quiescence"]["executionQuiescent"],
        json!(false),
        "the terminal and the resolution agree about physical quiescence"
    );
    assert!(
        terminal.recorded_at.as_str() <= record_event.recorded_at.as_str(),
        "the quiescence attestation is written after the terminal it explains"
    );

    fixture.cleanup();
}

/// A reply asks for two tools and the turn is stopped while the first one runs.
///
/// The second call was asked for and never reached. Before this was pinned, it left no
/// record at all: no `tool_call`, no intent, no result — so the durable log reported a
/// reply that asked for less than it did, and nothing distinguished "the model never
/// asked" from "the model asked and the stop dropped it on the floor".
///
/// The record each dropped call now leaves is the shape `contracts/turn-lifecycle.md`
/// §3.1 already assigns to tool state **A**: `outcome: not_started`,
/// `pairState: unpaired_synthetic`, class `cancelled`. Rule C5 keeps it out of
/// `toolResolutions` — a synthetic result has no descriptor and therefore no
/// `effectClass` to declare, and inventing one is `N-SYNTHETIC-RESOLVED`.
#[tokio::test(flavor = "multi_thread")]
async fn a_stop_between_two_calls_records_the_one_that_never_started() {
    let fixture = Fixture::new(
        "sibling",
        vec![tool_use_turn(vec![probe_call(1), probe_call(2)])],
    );
    let probe = Probe::new(vec![ProbeStep::UnknownUncooperative]);
    let cancel = CancelToken::new();
    let runner = fixture.runner(fixture.registry(probe.clone()));
    let request = fixture.request("submission:sibling", "do both things");
    let control = fixture.control(cancel.clone());
    let handle = tokio::spawn(async move { runner.run_turn(request, control).await });

    probe.started.notified().await;
    assert!(cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis()));
    probe.release.notify_one();

    let report = join_cancelled(handle).await;
    assert_eq!(report.terminal_state, TerminalState::Cancelled);

    let results: Vec<Value> = fixture
        .events()
        .into_iter()
        .filter(|event| event.category == Category::ToolResult)
        .map(|event| event.payload)
        .collect();
    assert_eq!(
        results.len(),
        2,
        "one result for the call that ran and one for the call the stop dropped: {results:#?}"
    );

    let dropped: Vec<&Value> = results
        .iter()
        .filter(|row| row["outcome"] == json!("not_started"))
        .collect();
    assert_eq!(
        dropped.len(),
        1,
        "exactly one call was asked for and never started: {results:#?}"
    );
    let dropped = dropped[0];
    assert_eq!(
        dropped["pairState"],
        json!("unpaired_synthetic"),
        "it has no operation, so it cannot claim to be a pair that closed"
    );
    assert_eq!(
        dropped["errorClass"],
        json!("cancelled"),
        "the reason is the stop, not a refusal and not a failure"
    );
    let summary = dropped["summary"].as_str().unwrap_or_default();
    assert!(
        summary.contains("not started") && summary.contains("test.cancelprobe"),
        "the record has to say which call never ran and why: {summary}"
    );

    // The running call is the one the resolution is about.
    let ran = results
        .iter()
        .find(|row| row["outcome"] == json!("outcome_unknown"))
        .expect("the call that entered execute has its own record");
    assert_eq!(ran["pairState"], json!("audit_only"));

    // And the synthetic record is audit-only: one dispatched operation, one resolution.
    let (_, document) = only_cancel_resolution(&fixture);
    let resolved = resolutions(&document);
    assert_eq!(
        resolved.len(),
        1,
        "a synthetic result must not be invented into a resolution (rule C5)"
    );
    assert_eq!(resolved[0]["outcome"], json!("outcome_unknown"));

    fixture.cleanup();
}
#[tokio::test(flavor = "multi_thread")]
async fn an_owner_that_is_being_destroyed_cannot_attest_quiescence() {
    let fixture = Fixture::new("owner-destroy", vec![tool_use_turn(vec![probe_call(1)])]);
    let probe = Probe::new(vec![ProbeStep::SucceedAfterBarrier]);
    let cancel = CancelToken::new();
    let runner = fixture.runner(fixture.registry(probe.clone()));
    let request = fixture.request("submission:owner-destroy", "do the thing");
    let control = fixture.control(cancel.clone());
    let handle = tokio::spawn(async move { runner.run_turn(request, control).await });

    probe.started.notified().await;
    let requested_at = pet_kernel::time::now_rfc3339_millis();
    assert!(cancel.cancel("owner_destroy", &requested_at));
    assert!(!cancel.cancel("user_stop", "2099-01-01T00:00:00.000Z"));
    assert_eq!(
        cancel.request(),
        Some(&("owner_destroy".into(), requested_at.clone()))
    );
    probe.release.notify_one();

    let report = join_cancelled(handle).await;

    let (record_event, cancel) = only_cancel_resolution(&fixture);
    let record = &cancel;
    assert_eq!(record["cancelReason"], json!("owner_destroy"));
    assert_eq!(record["requestedBy"], json!("owner_process"));
    assert_eq!(record["requestedAt"], json!(requested_at));
    assert_eq!(
        record["quiescenceAttested"],
        json!(false),
        "the owner cannot attest a stop it will not be around to observe"
    );
    assert_eq!(
        record["executionQuiescent"],
        json!(false),
        "unattested is reported conservatively, not as proof of a stop"
    );
    assert_eq!(record["logicalResultSettled"], json!(true));
    assert_eq!(record["reconcileOwner"], json!("next_start"));
    assert_eq!(
        record["quiescentAt"],
        Value::Null,
        "there is no attestation time for a stop nobody attested"
    );
    assert!(!report.execution_quiescent);

    // The operation committed before the seal and its result is durable, so it is a
    // fact even though the owner is going away.
    let events = fixture.events();
    let expected = facts_from_durable_records(&events);
    assert_eq!(expected.len(), 1, "the success is in the log: {expected:?}");
    let facts = fact_strings(&cancel);
    assert_eq!(
        facts, expected,
        "facts are the durable projection, nothing else"
    );
    let computed = payload_digest(&json!({
        "turnId": turn_id_of(&record_event),
        "partialFacts": facts.clone(),
    }))
    .expect("digest");
    assert_eq!(record["partialResultsDigest"], json!(computed));

    let reference = &record["partialResultsRef"];
    assert!(
        reference.is_object(),
        "a non-empty fact list has a blob: {reference}"
    );
    let bytes = fixture
        .store
        .get_blob(reference["digest"].as_str().expect("ref digest"))
        .expect("the facts blob is readable");
    assert_eq!(
        String::from_utf8(bytes.clone()).expect("utf-8"),
        canonicalize(&json!(facts.clone())).expect("canonical"),
        "the ref holds the canonical compact JSON array of the same facts"
    );
    assert_ne!(
        record["partialResultsDigest"],
        json!(sha256_digest(&bytes)),
        "the canonical facts digest is not the blob bytes' digest"
    );

    let all = resolutions(&cancel);
    assert_eq!(all.len(), 1);
    assert_eq!(all[0]["toolState"], json!("committed_before_cancel"));
    assert_eq!(all[0]["outcome"], json!("succeeded"));
    assert_eq!(all[0]["pairState"], json!("paired"));
    assert_eq!(all[0]["lateResultPolicy"], json!("not_applicable"));

    let terminal = terminal_event(&events);
    assert_eq!(
        terminal.payload["reasonCodes"][0]["code"],
        "owner_destroyed"
    );
    assert_eq!(
        terminal.payload["quiescence"]["executionQuiescent"],
        record["executionQuiescent"]
    );
    assert!(requested_at.as_str() <= terminal.recorded_at.as_str());
    assert!(
        terminal.recorded_at.as_str() <= record_event.recorded_at.as_str(),
        "the resolution is written after the terminal it explains"
    );

    fixture.cleanup();
}

/// The tool reported that it finished, but its result was never committed. Execution
/// is attested stopped, so the turn may call itself quiescent — and the effect is
/// still unknown, which is a different statement.
#[tokio::test(flavor = "multi_thread")]
async fn a_tool_that_stopped_leaves_an_unknown_effect_without_a_running_process() {
    let fixture = Fixture::new(
        "quiescent-unknown",
        vec![tool_use_turn(vec![probe_call(1)])],
    );
    let probe = Probe::new(vec![ProbeStep::UnknownQuiescent]);
    let cancel = CancelToken::new();
    let runner = fixture.runner(fixture.registry(probe.clone()));
    let request = fixture.request("submission:quiescent-unknown", "do the thing");
    let control = fixture.control(cancel.clone());
    let handle = tokio::spawn(async move { runner.run_turn(request, control).await });

    probe.started.notified().await;
    let requested_at = pet_kernel::time::now_rfc3339_millis();
    assert!(cancel.cancel("user_stop", &requested_at));
    probe.release.notify_one();

    let report = join_cancelled(handle).await;
    assert!(
        report.execution_quiescent,
        "the tool reported it finished; that is an attested stop"
    );
    assert!(report.side_effect_unknown);

    let (record_event, cancel) = only_cancel_resolution(&fixture);
    let record = &cancel;
    assert_eq!(record["executionQuiescent"], json!(true));
    assert_eq!(record["quiescenceAttested"], json!(true));
    assert_eq!(
        record["sideEffectUnknown"],
        json!(true),
        "a stopped process does not classify its effect"
    );
    assert!(
        record["quiescentAt"].is_string(),
        "an attested stop carries the time it was attested: {}",
        record["quiescentAt"]
    );

    let all = resolutions(&cancel);
    assert_eq!(all.len(), 1);
    assert_eq!(all[0]["toolState"], json!("completed_uncommitted"));
    assert_eq!(all[0]["outcome"], json!("outcome_unknown"));
    assert_eq!(all[0]["pairState"], json!("audit_only"));
    assert_eq!(all[0]["executionQuiescent"], json!(true));
    assert_eq!(all[0]["sideEffectUnknown"], json!(true));
    assert_eq!(all[0]["reconcileRequired"], json!(true));
    assert_eq!(all[0]["lateResultPolicy"], json!("audit_only"));
    assert!(
        fact_strings(&cancel).is_empty(),
        "an uncommitted result is not a fact"
    );

    let events = fixture.events();
    let terminal = terminal_event(&events);
    assert!(requested_at.as_str() <= terminal.recorded_at.as_str());
    assert!(
        record["quiescentAt"].as_str().expect("quiescentAt") <= record_event.recorded_at.as_str(),
        "the attestation cannot be newer than the record that states it"
    );

    fixture.cleanup();
}

/// The contract fixture's rule negatives are not decoration: the harness's own
/// write-time gate rejects the synthetic-resolution record the fixture calls
/// `N-SYNTHETIC-RESOLVED`, and accepts the cooperative positive beside it. A rule that
/// only lived in the fixture would be a comment.
#[test]
fn the_write_time_gate_rejects_the_fixtures_synthetic_resolution() {
    let path = contracts_dir()
        .join("fixtures")
        .join("turn")
        .join("cancel-boundaries.json");
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("cannot read {}: {error}", path.display()));
    let fixture: Value = serde_json::from_str(&text).expect("fixture parses");
    let records = fixture["records"].as_array().expect("records");

    let envelope = |record: &Value| {
        let mut cancel = record["cancel"].clone();
        // The write-time gate reads the published payload: the 19-field object.
        cancel
            .as_object_mut()
            .expect("cancel object")
            .retain(|key, _| key != "quiescentAt" || record["cancel"]["quiescentAt"].is_string());
        EventEnvelope {
            event_id: "event:gate-1".to_string(),
            schema_version: "g1-events-v1".to_string(),
            category: Category::CancelResolution,
            identity: serde_json::from_value(record["identity"].clone()).expect("identity"),
            sequence: 1,
            watermark: pet_kernel::event::Watermark {
                stage: pet_kernel::event::Stage::Durable,
                durable_at: "2026-11-14T03:00:00.500Z".to_string(),
                published_at: None,
                durable_commit: pet_kernel::event::DurableCommit {
                    transaction_id: "tx:gate".to_string(),
                    store_kind: "sqlite-wal".to_string(),
                    synchronous: "FULL".to_string(),
                    fsync_scope: None,
                },
            },
            recorded_at: "2026-11-14T03:00:00.500Z".to_string(),
            payload: record["cancel"].clone(),
        }
    };

    let synthetic = records
        .iter()
        .find(|record| record["recordId"] == json!("cancel:cr-synthetic-resolved"))
        .expect("the rule negative the fixture names");
    let error = pet_kernel::event::validate_event(&envelope(synthetic))
        .expect_err("a synthetic result cannot be resolved as an operation (C5)");
    assert!(
        error.contains("synthetic") && error.contains("audit-only"),
        "the gate has to name the rule it enforces: {error}"
    );

    let cooperative = records
        .iter()
        .find(|record| record["recordId"] == json!("cancel:cr-cooperative"))
        .expect("the cooperative positive");
    pet_kernel::event::validate_event(&envelope(cooperative))
        .expect("a cooperative cancel record passes the gate");
}

/// Two operations, one success and one failure, cancelled while the second ran. Only
/// the committed success is a fact; the failure still gets its own resolution. The
/// digest and the ref are recomputed independently from the durable rows, and the
/// tool's own natural-language summary ("probe finished") may not appear in the facts.
#[tokio::test(flavor = "multi_thread")]
async fn facts_come_only_from_committed_successes_and_are_recomputable() {
    let fixture = Fixture::new(
        "two-operations",
        vec![tool_use_turn(vec![probe_call(1), probe_call(2)])],
    );
    let probe = Probe::new(vec![ProbeStep::Succeed, ProbeStep::FailAfterBarrier]);
    let cancel = CancelToken::new();
    let runner = fixture.runner(fixture.registry(probe.clone()));
    let request = fixture.request("submission:two-operations", "do the thing");
    let control = fixture.control(cancel.clone());
    let handle = tokio::spawn(async move { runner.run_turn(request, control).await });

    // The first call commits and returns; the second is in flight at the barrier. The
    // cancel therefore lands between the two commits, with one result already durable.
    probe.started.notified().await;
    let requested_at = pet_kernel::time::now_rfc3339_millis();
    assert!(cancel.cancel("user_stop", &requested_at));
    probe.release.notify_one();

    let report = join_cancelled(handle).await;
    assert_eq!(report.tool_executions, 2, "both calls were dispatched");

    let (record_event, cancel) = only_cancel_resolution(&fixture);
    let events = fixture.events();
    let expected = facts_from_durable_records(&events);
    let facts = fact_strings(&cancel);
    assert_eq!(
        facts, expected,
        "facts are recomputed from the durable rows"
    );
    assert_eq!(facts.len(), 1, "one succeeded, one failed: {facts:?}");
    for fact in &facts {
        assert!(
            fact.starts_with("operation:")
                && fact.contains(":succeeded:sha256:")
                && !fact.contains("probe finished"),
            "a fact names a committed result record, never a summary: {fact}"
        );
    }

    let results: Vec<(&EventEnvelope, String)> = events
        .iter()
        .filter(|event| event.category == Category::ToolResult)
        .map(|event| (event, result_digest(event)))
        .collect();
    assert_eq!(results.len(), 2);
    for (event, digest) in &results {
        let named = facts.iter().any(|fact| fact.ends_with(digest));
        if event.payload["outcome"] == json!("succeeded") {
            assert!(
                named,
                "the successful result digest {digest} is the fact's name"
            );
        } else {
            assert!(
                !named,
                "a failed result's digest {digest} must never be a fact"
            );
        }
    }

    let computed = payload_digest(&json!({
        "turnId": turn_id_of(&record_event),
        "partialFacts": facts.clone(),
    }))
    .expect("digest");
    assert_eq!(cancel["partialResultsDigest"], json!(computed));

    let reference = &cancel["partialResultsRef"];
    let bytes = fixture
        .store
        .get_blob(reference["digest"].as_str().expect("ref digest"))
        .expect("facts blob");
    assert_eq!(
        String::from_utf8(bytes.clone()).expect("utf-8"),
        canonicalize(&json!(facts.clone())).expect("canonical")
    );
    assert_ne!(cancel["partialResultsDigest"], json!(sha256_digest(&bytes)));

    let all = resolutions(&cancel);
    assert_eq!(all.len(), 2, "every dispatched operation gets a resolution");
    let mut ids: Vec<String> = all
        .iter()
        .map(|resolution| {
            resolution["operationId"]
                .as_str()
                .expect("operationId")
                .to_string()
        })
        .collect();
    let sorted = {
        let mut copy = ids.clone();
        copy.sort();
        copy
    };
    assert_eq!(ids, sorted, "resolutions are ordered by operationId");
    ids.dedup();
    assert_eq!(ids.len(), 2, "one resolution per operation, no duplicates");
    let failed = all
        .iter()
        .find(|resolution| resolution["outcome"] == json!("failed"))
        .expect("the failing operation has a resolution");
    assert_eq!(failed["toolState"], json!("committed_before_cancel"));
    assert_eq!(failed["pairState"], json!("paired"));
    assert_eq!(failed["reconcileRequired"], json!(false));
    let succeeded = all
        .iter()
        .find(|resolution| resolution["outcome"] == json!("succeeded"))
        .expect("the succeeding operation has a resolution");
    assert_eq!(succeeded["toolState"], json!("committed_before_cancel"));
    assert_eq!(
        succeeded["leaseReleased"],
        json!(true),
        "a proven-stopped operation releases its hold on the branch"
    );

    fixture.cleanup();
}

/// A synthetic result keeps its audit trail without becoming a resolved operation:
/// an unknown tool name never became an operation, so `toolResolutions` stays empty
/// while the `tool_result` that answered the model stays in the log (ruling §3).
#[tokio::test(flavor = "multi_thread")]
async fn a_synthetic_result_stays_audit_only_and_is_not_a_resolution() {
    let fixture = Fixture::new(
        "synthetic-only",
        vec![tool_use_turn(vec![ScriptedToolCall {
            name: "no.such.tool".to_string(),
            arguments: json!({}),
            delay_ms: None,
        }])],
    );
    let probe = Probe::new(vec![ProbeStep::Succeed]);
    let cancel = CancelToken::new();
    let runner = fixture.runner(fixture.registry(probe.clone()));
    let request = fixture.request(
        "submission:synthetic-only",
        "call a tool that does not exist",
    );

    // Barrier: the synthetic result is durable. Then the human stops the turn, which is
    // the same order a real client produces (the refusal is answered, the stop lands).
    let watcher = {
        let store = fixture.store.clone();
        let cancel = cancel.clone();
        std::thread::spawn(move || {
            let deadline = std::time::Instant::now() + Duration::from_secs(60);
            loop {
                let events = store.read_all_events(SESSION, BRANCH).unwrap_or_default();
                if events
                    .iter()
                    .any(|event| event.category == Category::ToolResult)
                {
                    cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
                    return;
                }
                assert!(
                    std::time::Instant::now() < deadline,
                    "the synthetic result never appeared"
                );
                std::thread::yield_now();
            }
        })
    };
    let report = cancelled_report(
        runner
            .run_turn(request, fixture.control(cancel.clone()))
            .await
            .expect("the turn returns a report"),
    );
    watcher.join().expect("the watcher joins");

    let (record_event, cancel_record) = only_cancel_resolution(&fixture);
    assert_eq!(turn_id_of(&record_event), report.turn_id);
    assert!(
        resolutions(&cancel_record).is_empty(),
        "a synthetic result has no operation identity, so it is not a resolution: {:?}",
        resolutions(&cancel_record)
    );
    assert_eq!(
        report.tool_executions, 0,
        "no tool was ever executed, which is the fact the empty list is allowed to rest on"
    );
    assert_eq!(cancel_record["executionQuiescent"], json!(true));

    // The audit trail is still there: the model's call was answered, synthetically.
    let events = fixture.events();
    let synthetic: Vec<&EventEnvelope> = events
        .iter()
        .filter(|event| event.category == Category::ToolResult)
        .collect();
    assert_eq!(synthetic.len(), 1, "one answered call");
    assert_eq!(
        synthetic[0].payload["pairState"],
        json!("unpaired_synthetic"),
        "the durable record says the result was never an operation pair"
    );

    fixture.cleanup();
}

/// A turn cancelled before its first step has no operations at all. That is still a
/// legal resolution: an empty fact list, a digest of the empty set, and no ref.
#[tokio::test(flavor = "multi_thread")]
async fn an_empty_fact_set_is_still_digested_and_has_no_ref() {
    let fixture = Fixture::new(
        "empty",
        vec![ScriptedTurn::text("this answer is never requested")],
    );
    let probe = Probe::new(vec![ProbeStep::Succeed]);
    let cancel = CancelToken::new();
    let requested_at = pet_kernel::time::now_rfc3339_millis();
    assert!(cancel.cancel("user_stop", &requested_at));

    let runner = fixture.runner(fixture.registry(probe.clone()));
    let request = fixture.request("submission:empty", "do the thing");
    let report = cancelled_report(
        runner
            .run_turn(request, fixture.control(cancel.clone()))
            .await
            .expect("the turn returns a report"),
    );
    assert_eq!(report.model_calls, 0, "a cancelled turn calls no model");
    assert_eq!(probe.calls.load(Ordering::SeqCst), 0);

    let (record_event, cancel) = only_cancel_resolution(&fixture);
    assert!(
        fact_strings(&cancel).is_empty(),
        "nothing was committed, so nothing is a fact"
    );
    assert_eq!(
        cancel["partialResultsRef"],
        Value::Null,
        "the empty set has no blob reference"
    );
    assert_eq!(resolutions(&cancel).len(), 0);
    assert_eq!(
        cancel["partialResultsDigest"],
        json!(payload_digest(&json!({
            "turnId": turn_id_of(&record_event),
            "partialFacts": Vec::<String>::new(),
        }))
        .expect("digest")),
        "the empty set is still digested"
    );
    assert_eq!(cancel["executionQuiescent"], json!(true));
    assert_eq!(cancel["sideEffectUnknown"], json!(false));
    assert_eq!(cancel["logicalResultSettled"], json!(true));
    assert_eq!(cancel["quiescenceAttested"], json!(true));

    let events = fixture.events();
    let terminal = terminal_event(&events);
    assert!(requested_at.as_str() <= terminal.recorded_at.as_str());

    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// Contract conformance
// ---------------------------------------------------------------------------

fn contracts_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(|path| path.parent())
        .expect("workspace root")
        .join("contracts")
}

fn turn_lifecycle_validator() -> jsonschema::Validator {
    let path = contracts_dir().join("turn-lifecycle.schema.json");
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("cannot read {path:?}: {error}"));
    let schema: Value =
        serde_json::from_str(&text).unwrap_or_else(|error| panic!("{path:?}: {error}"));
    jsonschema::validator_for(&schema)
        .unwrap_or_else(|error| panic!("schema does not compile: {error}"))
}

fn schema_errors(validator: &jsonschema::Validator, instance: &Value) -> Vec<String> {
    validator
        .iter_errors(instance)
        .map(|error| format!("{error} at {}", error.instance_path))
        .collect()
}

/// The record the loop writes is the document the frozen contract describes — checked
/// with a real JSON Schema engine against the shipped schema, not with a shape the
/// implementation already agrees with. Two shapes are exercised: a stop this process
/// can attest, and a destroyed owner that cannot. The mutations at the end prove the
/// refinements are live rather than permissive.
#[tokio::test(flavor = "multi_thread")]
async fn the_record_satisfies_the_turn_lifecycle_contract() {
    let validator = turn_lifecycle_validator();

    // (1) An attested stop with one committed success.
    let attested = Fixture::new(
        "contract-attested",
        vec![tool_use_turn(vec![probe_call(1)])],
    );
    let probe = Probe::new(vec![ProbeStep::SucceedAfterBarrier]);
    let cancel = CancelToken::new();
    let runner = attested.runner(attested.registry(probe.clone()));
    let request = attested.request("submission:contract-attested", "do the thing");
    let handle = tokio::spawn({
        let control = attested.control(cancel.clone());
        async move { runner.run_turn(request, control).await }
    });
    probe.started.notified().await;
    assert!(cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis()));
    probe.release.notify_one();
    join_cancelled(handle).await;

    let (record_event, cancel) = only_cancel_resolution(&attested);
    let document = record_document(&record_event, &cancel);
    let errors = schema_errors(&validator, &document);
    assert!(
        errors.is_empty(),
        "the attested record is not schema-valid:\n{}",
        errors.join("\n")
    );

    // (2) A destroyed owner: the logical seal without an attestation.
    let unattested = Fixture::new(
        "contract-unattested",
        vec![tool_use_turn(vec![probe_call(1)])],
    );
    let probe = Probe::new(vec![ProbeStep::SucceedAfterBarrier]);
    let cancel = CancelToken::new();
    let runner = unattested.runner(unattested.registry(probe.clone()));
    let request = unattested.request("submission:contract-unattested", "do the thing");
    let handle = tokio::spawn({
        let control = unattested.control(cancel.clone());
        async move { runner.run_turn(request, control).await }
    });
    probe.started.notified().await;
    assert!(cancel.cancel("owner_destroy", &pet_kernel::time::now_rfc3339_millis()));
    probe.release.notify_one();
    join_cancelled(handle).await;

    let (destroyed_event, destroyed) = only_cancel_resolution(&unattested);
    let destroyed_document = record_document(&destroyed_event, &destroyed);
    let errors = schema_errors(&validator, &destroyed_document);
    assert!(
        errors.is_empty(),
        "the unattested record is not schema-valid:\n{}",
        errors.join("\n")
    );

    // (3) The refinements must reject what they exist to reject.
    let mut claimed = document.clone();
    claimed["cancel"]["quiescenceAttested"] = json!(false);
    claimed["cancel"]["executionQuiescent"] = json!(true);
    assert!(
        !schema_errors(&validator, &claimed).is_empty(),
        "an unattested owner may not claim quiescence"
    );

    let mut uncommitted = document.clone();
    uncommitted["cancel"]["toolResolutions"][0]["toolState"] = json!("committed_before_cancel");
    uncommitted["cancel"]["toolResolutions"][0]["outcome"] = json!("outcome_unknown");
    assert!(
        !schema_errors(&validator, &uncommitted).is_empty(),
        "a committed result cannot have an unknown outcome"
    );

    let mut undigested = document.clone();
    undigested["cancel"]["partialResultsDigest"] = json!("not-a-digest");
    assert!(
        !schema_errors(&validator, &undigested).is_empty(),
        "a fact set without a canonical digest is not a record"
    );

    let mut missing_facts = document.clone();
    missing_facts["cancel"]
        .as_object_mut()
        .expect("cancel object")
        .remove("partialFacts");
    assert!(
        !schema_errors(&validator, &missing_facts).is_empty(),
        "the fact list is required"
    );

    attested.cleanup();
    unattested.cleanup();
}
