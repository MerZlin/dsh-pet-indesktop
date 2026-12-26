//! `partialResultsRef` is this turn's committed work on every terminal that has any.
//!
//! `contracts/turn-lifecycle.schema.json` says it in one sentence: partial results
//! survive a failed/cancelled/budget terminal state, and **only a no-progress turn may
//! leave this null**. Three settlements did not obey it (T13, W57):
//!
//! * a `verification_failed` settlement — a turn that really wrote a file and then failed
//!   the check — pointed at nothing at all, so the file the turn had already changed had
//!   no entry point in the record;
//! * a bare `failed` (a request that broke after a write had committed) had the same gap;
//! * the cancel settlement pointed at the turn's **narrative fact list** rather than at
//!   its committed operations. On a turn with nothing in memory that list opens with the
//!   75-byte sentence `memory: nothing to inject for this turn (…)`, so the field was
//!   present and named a memory note: an entry point into nothing reads worse than an
//!   absent one.
//!
//! All three are pinned here against a real store, the real `fs.write` tool and a real
//! verification process — not against a mock. The assertions are on the durable
//! `turn_terminal` and on the bytes the turn's own tool put on disk:
//!
//! 1. the blob the terminal names parses as the canonical fact array
//!    (`operation:<id>:succeeded:<digest>`), and one of its facts names the operation
//!    whose `tool_result` the store holds;
//! 2. the workspace really holds what that operation wrote.
//!
//! W51 (`provider_overflow_recovery.rs`) pinned the third settlement — the pre-send window
//! refusal — which already produced this shape. All three now agree, and a turn that
//! committed nothing still reports `null` on the cancel path
//! (`cancel_resolution.rs`, `an_empty_fact_set_is_still_digested_and_has_no_ref`).

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_kernel::canonical::payload_digest;
use pet_kernel::event::{
    Category, EventEnvelope, OperationState, Outcome, PairState, TerminalState, ToolResultPayload,
};
use pet_kernel::ports::{
    MemoryInjection, MemorySource, MemoryTurnScope, PermissionMode, VerifyMode, VerifySpec,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{NewEvent, Store, StoreOptions};

const SESSION: &str = "session:s1";
const BRANCH: &str = "branch:b1";

/// The bytes the turn writes before it is either cancelled or judged.
const WRITTEN: &str = "the bytes this turn committed before it was interrupted";

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

/// A real process that exits 1: a check the work does not meet.
fn failing_argv() -> Vec<String> {
    let parts: &[&str] = if cfg!(windows) {
        &["cmd", "/c", "exit", "1"]
    } else {
        &["sh", "-c", "exit 1"]
    };
    parts.iter().map(|part| part.to_string()).collect()
}

fn failing_spec(workspace: &Path) -> VerifySpec {
    VerifySpec {
        mode: VerifyMode::Command,
        command: failing_argv(),
        cwd: workspace.to_path_buf(),
        expect_exit_code: 0,
        expect_file: None,
        expect_digest: None,
        artifacts: Vec::new(),
    }
}

/// A backend that serves memory and has nothing to inject for this turn.
///
/// `None` (no backend at all) is a different fact and would leave the turn's narrative
/// fact list empty; `Some(empty)` is what T13 measured, and it makes the turn record the
/// sentence `memory: nothing to inject for this turn (…)` as its only fact.
struct QuietMemory;

impl MemorySource for QuietMemory {
    fn injection_for_turn(&self, _scope: &MemoryTurnScope) -> Option<MemoryInjection> {
        Some(MemoryInjection {
            lines: Vec::new(),
            refs: Vec::new(),
            omitted: 0,
            scopes: Vec::new(),
        })
    }
}

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    runner: TurnRunner,
    identity: Identity,
}

impl Fixture {
    fn new(label: &str, script: Script) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-partial-results-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:partial",
            1,
        ))
        .expect("store opens");
        let policy = PolicyConfig::for_workspace(&display(&workspace), 1)
            .journal_root(&display(&root.join("store")));
        let provider = Arc::new(ScriptedProvider::new(script));
        let config = LoopConfig {
            provider_id: provider.script().provider_id.clone(),
            model_id: provider.script().model_id.clone(),
            interactive: true,
            ui_available: true,
            mode: PermissionMode::Interactive,
            ..LoopConfig::default()
        };
        let runner = TurnRunner::new(
            store.clone(),
            provider,
            pet_tools::registry(&workspace),
            policy,
            Arc::new(ProcessVerifier::new()),
            config,
        )
        // Memory is wired on purpose: the cancel settlement used to point
        // `partialResultsRef` at this backend's sentence instead of at the work.
        .with_memory_source(Arc::new(QuietMemory));
        let identity = Identity::new(
            "profile:test",
            "instance:partial",
            1,
            "backend:local-harness",
            SESSION,
            BRANCH,
        )
        .with_turn("turn:t1");
        Fixture {
            root,
            workspace,
            store,
            runner,
            identity,
        }
    }

    fn control(&self, cancel: CancelToken) -> TurnControl {
        TurnControl {
            cancel,
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    fn request(&self, text: &str, verification: Option<VerifySpec>) -> TurnRequest {
        let payload = match &verification {
            Some(spec) => json!({
                "text": text,
                "verification": {
                    "command": spec.command,
                    "cwd": display(&spec.cwd),
                    "expectExitCode": spec.expect_exit_code,
                },
            }),
            None => json!({"text": text}),
        };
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
            payload_digest: payload_digest(&payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: text.to_string(),
            verification,
            attachments: Vec::new(),
        }
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.store
            .read_all_events(SESSION, BRANCH)
            .expect("read events")
    }

    /// The runner holds its own handle on the store, so it goes first: a directory whose
    /// sqlite file is still open cannot be removed on Windows, and a fixture that leaks
    /// one temp tree per run is litter the next lane has to explain.
    fn cleanup(self) {
        let Fixture {
            root,
            store,
            runner,
            ..
        } = self;
        drop(runner);
        drop(store);
        let _ = std::fs::remove_dir_all(&root);
    }
}

fn terminal_event(events: &[EventEnvelope]) -> &EventEnvelope {
    events
        .iter()
        .find(|event| event.category == Category::TurnTerminal)
        .expect("the turn is settled by a terminal record")
}

fn reason_codes(terminal: &EventEnvelope) -> String {
    terminal.payload["reasonCodes"].to_string()
}

/// The one operation whose result the store holds, as the fact the terminal has to name.
fn committed_operation(events: &[EventEnvelope]) -> (String, String) {
    let result = events
        .iter()
        .find(|event| {
            event.category == Category::ToolResult && event.payload["outcome"] == json!("succeeded")
        })
        .expect("the write tool of this turn really ran and succeeded");
    let operation_id = result.payload["operationId"]
        .as_str()
        .expect("operationId")
        .to_string();
    let digest = payload_digest(&result.payload).expect("the result's own digest");
    (operation_id, digest)
}

/// The facts the terminal points at, read back out of the store as the record's bytes.
fn partial_facts(store: &Store, reference: &Value) -> Vec<String> {
    let digest = reference
        .get("digest")
        .and_then(Value::as_str)
        .unwrap_or_default();
    let bytes = store
        .get_blob(digest)
        .unwrap_or_else(|error| panic!("the blob the terminal names is not readable: {error}"));
    let text = String::from_utf8_lossy(&bytes).to_string();
    let parsed: Value = serde_json::from_str(&text).unwrap_or_else(|_| {
        panic!(
            "`partialResultsRef` has to point at this turn's canonical fact array; it points \
             at {} byte(s) that are not one: {text:?}",
            bytes.len()
        )
    });
    let facts = parsed
        .as_array()
        .unwrap_or_else(|| panic!("the partial-results blob holds the fact array: {parsed}"));
    facts
        .iter()
        .filter_map(|fact| fact.as_str().map(str::to_string))
        .collect()
}

// ---------------------------------------------------------------------------
// 1. Verification failed, and the turn really did write a file first.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_turn_whose_verification_failed_hands_over_the_work_it_committed() {
    let fixture = Fixture::new(
        "verification-failed",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({"path": "note.md", "content": WRITTEN}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("I wrote the note."),
        ]),
    );
    let spec = failing_spec(&fixture.workspace);
    let report = fixture
        .runner
        .run_turn(
            fixture.request("write the note and make the check pass", Some(spec)),
            fixture.control(CancelToken::new()),
        )
        .await
        .expect("the turn settles");

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "{:?}",
        report.reason_codes
    );

    let written = std::fs::read_to_string(fixture.workspace.join("note.md"))
        .expect("the write tool of this turn really wrote the file");
    assert_eq!(written, WRITTEN, "the product is the bytes on disk");

    let events = fixture.events();
    let terminal = terminal_event(&events);
    assert!(
        reason_codes(terminal).contains("verification_failed"),
        "the check ran and did not pass: {}",
        reason_codes(terminal)
    );

    let (operation_id, result_digest) = committed_operation(&events);
    let reference = &terminal.payload["partialResultsRef"];
    assert!(
        reference.is_object(),
        "a turn that wrote a file and then failed the check must not settle without an \
         entry point into that file: {}",
        terminal.payload
    );
    let facts = partial_facts(&fixture.store, reference);
    let expected = format!("{operation_id}:succeeded:{result_digest}");
    assert!(
        facts.iter().any(|fact| fact == &expected),
        "the partial result names this turn's own operation and its result digest \
         ({expected}): {facts:?}"
    );

    // The two records the contract keeps apart stay apart: the verdict is the
    // verification's, and the partial results are the work.
    assert_eq!(
        terminal.payload["verificationId"].as_str(),
        report.verification_id.as_deref(),
        "the terminal names the verification that did not pass: {}",
        terminal.payload
    );

    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 2. The user stops the turn after its write tool committed.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_cancelled_turn_points_at_the_work_it_committed_not_at_a_memory_note() {
    let fixture = Fixture::new(
        "cancelled",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({"path": "note.md", "content": WRITTEN}),
                delay_ms: None,
            }]),
            // The second round is the one the stop lands in — the ordinary shape of a
            // user hitting stop while the model is thinking. The delay is pacing, not a
            // sleep the assertion rests on: the stop is accepted as soon as the write's
            // result is durable, and every settlement point checks the token.
            ScriptedTurn {
                delay_ms: Some(1_500),
                ..ScriptedTurn::text("I wrote the note.")
            },
        ]),
    );
    let cancel = CancelToken::new();
    let watcher = {
        let store = fixture.store.clone();
        let cancel = cancel.clone();
        std::thread::spawn(move || {
            let deadline = Instant::now() + Duration::from_secs(60);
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
                    Instant::now() < deadline,
                    "the write's result never became durable"
                );
                std::thread::yield_now();
            }
        })
    };
    let report = fixture
        .runner
        .run_turn(
            fixture.request("write the note", None),
            fixture.control(cancel.clone()),
        )
        .await
        .expect("the turn returns a report");
    watcher.join().expect("the watcher joins");

    assert_eq!(
        report.terminal_state,
        TerminalState::Cancelled,
        "{:?}",
        report.reason_codes
    );

    let written = std::fs::read_to_string(fixture.workspace.join("note.md"))
        .expect("the write tool of this turn really wrote the file");
    assert_eq!(written, WRITTEN, "the product is the bytes on disk");

    let events = fixture.events();
    let terminal = terminal_event(&events);
    let (operation_id, result_digest) = committed_operation(&events);

    let reference = &terminal.payload["partialResultsRef"];
    assert!(
        reference.is_object(),
        "a cancelled turn that committed an operation must hand the user an entry point \
         into it: {}",
        terminal.payload
    );
    let facts = partial_facts(&fixture.store, reference);
    let expected = format!("{operation_id}:succeeded:{result_digest}");
    assert!(
        facts.iter().any(|fact| fact == &expected),
        "the partial result names this turn's own operation and its result digest \
         ({expected}): {facts:?}"
    );
    assert!(
        facts.iter().all(|fact| !fact.starts_with("memory:")),
        "the turn's narrative fact list is not a partial result: {facts:?}"
    );

    // The cancel resolution states the same facts, so the two records cannot disagree
    // about what survived the stop.
    let resolution = events
        .iter()
        .find(|event| event.category == Category::CancelResolution)
        .expect("a cancelled turn writes its resolution")
        .payload
        .clone();
    assert_eq!(
        resolution["partialFacts"],
        json!(facts),
        "the terminal and the cancel resolution name the same committed work"
    );

    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 3. A request broke after the write committed: a bare `failed`, not a verdict.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_turn_whose_request_broke_still_hands_over_the_work_it_committed() {
    // The same sentence covers this settlement: it is `failed`, nothing judged the work,
    // and the turn committed a file before the request that broke. A `null` here would
    // say "no progress" about a turn that made some.
    let fixture = Fixture::new(
        "provider-error",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({"path": "note.md", "content": WRITTEN}),
                delay_ms: None,
            }]),
            ScriptedTurn {
                fail: Some("the endpoint closed the stream before the answer".to_string()),
                ..ScriptedTurn::text("")
            },
        ]),
    );
    let report = fixture
        .runner
        .run_turn(
            fixture.request("write the note, then tell me about it", None),
            fixture.control(CancelToken::new()),
        )
        .await
        .expect("the broken request is settled, not raised");

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "{:?}",
        report.reason_codes
    );

    let written = std::fs::read_to_string(fixture.workspace.join("note.md"))
        .expect("the write tool of the first round really wrote the file");
    assert_eq!(written, WRITTEN);

    let events = fixture.events();
    let terminal = terminal_event(&events);
    assert!(
        reason_codes(terminal).contains("provider_error"),
        "the request's own failure is the reason: {}",
        reason_codes(terminal)
    );
    let (operation_id, result_digest) = committed_operation(&events);
    let reference = &terminal.payload["partialResultsRef"];
    assert!(
        reference.is_object(),
        "a turn that committed a write before the request broke must not settle with a \
         `null` that reads as \"no progress\": {}",
        terminal.payload
    );
    let facts = partial_facts(&fixture.store, reference);
    let expected = format!("{operation_id}:succeeded:{result_digest}");
    assert!(
        facts.iter().any(|fact| fact == &expected),
        "the partial result names this turn's own operation and its result digest \
         ({expected}): {facts:?}"
    );

    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 4. The process died after its write committed: the restart names the work.
// ---------------------------------------------------------------------------
//
// The fourth settlement is the one nobody's loop is left to write: startup recovery.
// Its terminal is `failed`, and the work the dead turn had committed is still there —
// a durable `tool_result` row per operation that got that far. The in-memory operation
// ledger died with the process, but it was only ever a projection of those same rows
// (`outcome`, `operationId`, and the payload's own digest), so the restart can state
// the identical facts rather than a `null` that reads as "nothing happened".

const CRASH_SESSION: &str = "session:crash";
const CRASH_BRANCH: &str = "branch:crash";
const CRASH_TURN: &str = "turn:crash";
const CRASH_OPERATION: &str = "operation:crash-write";

fn crash_identity(instance_epoch: u64) -> Identity {
    Identity::new(
        "profile:test",
        "instance:partial",
        instance_epoch,
        "backend:local-harness",
        CRASH_SESSION,
        CRASH_BRANCH,
    )
}

fn crash_fixture(label: &str) -> (PathBuf, PathBuf, Store) {
    let root = std::env::temp_dir().join(format!(
        "pet-partial-results-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:partial",
        1,
    ))
    .expect("store opens");
    (root, workspace, store)
}

/// The shape a restart finds after a write committed and the process died before the
/// turn could reach a terminal: the result row is durable, the turn is not settled.
///
/// The file is really written, and the result payload really says so, because the point
/// of the assertion is that the fact names work that exists — not a record about nothing.
fn seed_committed_write(store: &Store, workspace: &Path) -> String {
    let identity = crash_identity(1).with_turn(CRASH_TURN);
    let operation = identity.clone().with_operation(CRASH_OPERATION);
    std::fs::write(workspace.join("note.md"), WRITTEN).expect("the write the result is about");
    store
        .record_turn_start(&identity, CRASH_TURN, Some("submission:crash"))
        .expect("turn start");
    let result = serde_json::to_value(ToolResultPayload {
        operation_id: CRASH_OPERATION.to_string(),
        outcome: Outcome::Succeeded,
        pair_state: PairState::Paired,
        tool_name: None,
        target: None,
        output_ref: None,
        output_digest: Some(pet_kernel::canonical::sha256_digest(WRITTEN.as_bytes())),
        summary: Some("wrote note.md".to_string()),
        exit_code: None,
        error_class: None,
        truncated: Some(false),
        execution_quiescent: Some(true),
        late_notice: None,
        media: None,
        artifacts: None,
        plan_revision: None,
    })
    .expect("result payload");
    let result_digest = payload_digest(&result).expect("the result's own digest");
    store
        .append_events(vec![
            NewEvent::new(
                "event:crash-started",
                Category::OperationTransition,
                &operation,
                json!({
                    "operationId": CRASH_OPERATION,
                    "fromState": "authorized",
                    "toState": "started",
                }),
            ),
            NewEvent::new(
                "event:crash-result",
                Category::ToolResult,
                &operation,
                result,
            ),
            NewEvent::new(
                "event:crash-committed",
                Category::OperationTransition,
                &operation,
                json!({
                    "operationId": CRASH_OPERATION,
                    "fromState": "observed",
                    "toState": "committed",
                }),
            ),
        ])
        .expect("the dead turn's records");
    store
        .set_operation_state(&identity, CRASH_OPERATION, OperationState::Committed, None)
        .expect("operation state");
    result_digest
}

/// The crash shape with nothing to show for it: an operation that started and never
/// recorded a result. This is the case a `null` is *for*.
fn seed_started_only(store: &Store) {
    let identity = crash_identity(1).with_turn(CRASH_TURN);
    let operation = identity.clone().with_operation(CRASH_OPERATION);
    store
        .record_turn_start(&identity, CRASH_TURN, Some("submission:crash"))
        .expect("turn start");
    store
        .append_events(vec![NewEvent::new(
            "event:crash-started",
            Category::OperationTransition,
            &operation,
            json!({
                "operationId": CRASH_OPERATION,
                "fromState": "authorized",
                "toState": "started",
            }),
        )])
        .expect("started transition");
    store
        .set_operation_state(&identity, CRASH_OPERATION, OperationState::Started, None)
        .expect("operation state");
}

fn recovery_terminal(store: &Store) -> EventEnvelope {
    store
        .read_turn_terminal(CRASH_SESSION, CRASH_BRANCH, Some(CRASH_TURN))
        .expect("the terminal is readable")
        .expect("recovery sealed the turn")
}

#[test]
fn a_restart_hands_over_the_work_the_dead_turn_committed() {
    let (root, workspace, store) = crash_fixture("restart-committed");
    let result_digest = seed_committed_write(&store, &workspace);

    let outcome = pet_loop::recover(&store, &crash_identity(2)).expect("recovery runs");
    assert_eq!(outcome.model_calls, 0, "recovery never calls a model");
    assert_eq!(outcome.tool_reruns, 0, "recovery never re-runs a tool");
    assert_eq!(outcome.settled.len(), 1, "one open turn, one settlement");

    let terminal = recovery_terminal(&store);
    assert_eq!(
        terminal.payload["terminalState"],
        json!("failed"),
        "a turn nobody finished settles as failed: {}",
        terminal.payload
    );

    let expected = format!("{CRASH_OPERATION}:succeeded:{result_digest}");
    let reference = &terminal.payload["partialResultsRef"];
    assert!(
        reference.is_object(),
        "a restart that finds a committed write must hand over an entry point into it, \
         exactly as the cancel, budget and provider-failure terminals do; it settled with {}",
        terminal.payload
    );
    let facts = partial_facts(&store, reference);
    assert!(
        facts.iter().any(|fact| fact == &expected),
        "the fact names the operation the store holds a result for and that result's own \
         digest ({expected}): {facts:?}"
    );

    // The same formula as the three in-process settlements, so a reader comparing a
    // recovered turn with a cancelled one is comparing the same thing: `{turnId,
    // partialFacts}` under the canonical digest.
    let settlement = store
        .get_blob(&outcome.settled[0].settlement_ref)
        .expect("the settlement record is addressable");
    let settlement: Value = serde_json::from_slice(&settlement).expect("settlement json");
    assert_eq!(
        settlement["partialResultsDigest"],
        json!(
            payload_digest(&json!({"turnId": CRASH_TURN, "partialFacts": facts}))
                .expect("the digest the other settlements state")
        ),
        "the settlement record states the digest of the very facts its terminal names"
    );

    // The fact is about bytes that exist, not about a record of nothing.
    assert_eq!(
        std::fs::read_to_string(workspace.join("note.md")).expect("the file is still there"),
        WRITTEN
    );

    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_restart_that_finds_no_committed_work_still_reports_null() {
    let (root, _workspace, store) = crash_fixture("restart-no-work");
    seed_started_only(&store);

    let outcome = pet_loop::recover(&store, &crash_identity(2)).expect("recovery runs");
    assert_eq!(outcome.settled.len(), 1);

    let terminal = recovery_terminal(&store);
    assert!(
        terminal.payload["partialResultsRef"].is_null(),
        "a turn that committed nothing is the one case the contract leaves null for: {}",
        terminal.payload
    );
    assert_eq!(
        terminal.payload["pendingItems"],
        json!([format!("{CRASH_OPERATION}: reconcile required")]),
        "what is still owed is stated where a reader looks for it: {}",
        terminal.payload
    );

    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}
