//! P1-11 and P1-13: where a failed turn first went wrong, and what a running turn has
//! spent.
//!
//! Two gaps, both about a *turn in progress* rather than about the record it leaves:
//!
//! * **P1-13.** The six metered dimensions of `contracts/budget.md` only existed after the
//!   turn ended — `budgetMeasurement` in the closing snapshot states them, and it is
//!   written at the trigger. A product watching a live turn had no "used / ceiling" reading
//!   at all. Now every settled model round and every dispatched tool call reports one on the
//!   transport's diagnostic channel, under `pet_loop::readout::RUNNING_BUDGET_DIAGNOSTIC`.
//! * **P1-11.** `reasonCodes` was an array with no stated order, so "where did this turn
//!   first go wrong" was answered by reading the *last* error — or by reading whichever code
//!   the closing branch happened to push first. The order is now the meaning: the earliest
//!   failure the turn observed is first, and the rest follow in the order they were added.
//!
//! The cases pinned here:
//!
//! * `a_running_turn_reports_used_against_ceiling_and_only_ever_grows` — readings arrive
//!   *during* the turn (some strictly before its last request), they carry the ceiling beside
//!   the usage, every number is non-decreasing, and the last one agrees with the report;
//! * `a_failed_turn_puts_the_first_error_first` — a turn that retried an empty completion and
//!   then died on a provider error reports both, earliest first, in the durable terminal and
//!   in the report alike.

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};

use pet_kernel::event::{Category, EventEnvelope, TerminalState};
use pet_kernel::ports::{PermissionMode, ProviderErrorClass};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    recover, ApprovalDecision, DisplaySink, DisplayUpdate, LoopConfig, ProcessVerifier,
    ScriptedBroker, SharedSteering, TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

/// The diagnostic kind the live reading travels under, spelled out here rather than
/// imported: the test is about the wire a product reads, so it must fail if that word
/// changes silently.
const RUNNING_BUDGET_KIND: &str = "budget";

/// The ceilings this fixture runs under, so an assertion can compare a reading against them
/// without re-deriving them from the config.
/// Six, not eight: the reading is a **half-way** report, so the fixture has to make the turn
/// cross the halfway mark while it still has requests left. With a ceiling of eight and four
/// requests in the script, the crossing *is* the last request, and the reading then proves
/// nothing about being readable before the end.
const MAX_MODEL_REQUESTS: u64 = 6;
const MAX_WALL_CLOCK_MS: u64 = 60_000;

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

/// Keeps every diagnostic the loop reported, so "a running client could read this" is a
/// fact a test checks instead of a claim about a `NullDisplay`.
#[derive(Default)]
struct RecordingDisplay {
    diagnostics: Mutex<Vec<(String, String)>>,
}

impl RecordingDisplay {
    /// The notes of one kind, in the order they were reported.
    fn notes(&self, kind: &str) -> Vec<String> {
        self.diagnostics
            .lock()
            .expect("diagnostics lock")
            .iter()
            .filter(|(entry, _)| entry == kind)
            .map(|(_, note)| note.clone())
            .collect()
    }
}

impl DisplaySink for RecordingDisplay {
    fn display(&self, _update: DisplayUpdate<'_>) {}
    fn diagnostic(&self, _identity: &Identity, kind: &str, note: &str) {
        self.diagnostics
            .lock()
            .expect("diagnostics lock")
            .push((kind.to_string(), note.to_string()));
    }
    fn durable(&self, _event: &EventEnvelope) {}
}

struct Fixture {
    root: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
    display: Arc<RecordingDisplay>,
    identity: Identity,
    workspace: PathBuf,
}

impl Fixture {
    fn new(label: &str, build: impl FnOnce(&Path) -> Vec<ScriptedTurn>) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-loop-readout-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:loop-readout",
            1,
        ))
        .expect("store opens");
        let turns = build(&workspace);
        Fixture {
            root,
            store,
            provider: Arc::new(ScriptedProvider::new(Script::new(turns))),
            display: Arc::new(RecordingDisplay::default()),
            identity: Identity::new(
                "profile:test",
                "instance:loop-readout",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
            workspace,
        }
    }

    fn cleanup(self) {
        drop(self.store);
        let _ = std::fs::remove_dir_all(&self.root);
    }

    fn runner(&self) -> TurnRunner {
        let config = LoopConfig {
            provider_id: self.provider.script().provider_id.clone(),
            model_id: self.provider.script().model_id.clone(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            budget: pet_loop::BudgetConfig {
                // Neither spend ceiling may fire: this fixture is about reading the numbers
                // while the turn runs, not about being stopped by them.
                max_tokens: None,
                max_model_requests: Some(MAX_MODEL_REQUESTS),
                max_wall_clock_ms: MAX_WALL_CLOCK_MS,
            },
            // The reading has to state the ceiling this turn really runs under, and an
            // unstated wall clock is deliberately not a ceiling: the fixture declares it
            // here so the number it asserts is a declaration, not the build's default.
            wall_clock_explicit: true,
            ..LoopConfig::default()
        };
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            pet_tools::registry(&self.workspace),
            PolicyConfig::for_workspace(&display(&self.workspace), 1)
                .journal_root(&display(&self.root.join("store"))),
            Arc::new(ProcessVerifier::new()),
            config,
        )
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: self.display.clone(),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    fn request(&self, text: &str) -> TurnRequest {
        let payload = json!({"text": text});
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

    async fn run(&self, text: &str) -> pet_loop::TurnReport {
        self.runner()
            .run_turn(self.request(text), self.control())
            .await
            .expect("the turn runs")
    }

    /// The durable `turn_terminal` record, read back out of the store.
    fn terminal(&self) -> Value {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
            .into_iter()
            .find(|event| event.category == Category::TurnTerminal)
            .expect("a terminal event")
            .payload
    }
}

/// One `fs.read` of a file this fixture wrote, so every call is a real dispatch of the real
/// tool and the turn genuinely advances a step at a time.
fn read_a_file(file: &Path) -> ScriptedTurn {
    ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: "fs.read".to_string(),
        arguments: json!({"path": display(file)}),
        delay_ms: None,
    }])
}

/// A reading as a test can compare it: the four monotonic numbers, in one tuple.
fn counters(reading: &Value) -> (u64, u64, u64, u64) {
    let number = |name: &str| {
        reading[name]
            .as_u64()
            .unwrap_or_else(|| panic!("a reading must carry {name} as a number: {reading}"))
    };
    (
        number("rounds"),
        number("modelCalls"),
        number("tokensSpent"),
        number("wallClockUsedMs"),
    )
}

/// P1-13: the turn reports what it has used against what it may use, while it runs.
#[tokio::test(flavor = "multi_thread")]
async fn a_running_turn_reports_used_against_ceiling_and_only_ever_grows() {
    let fixture = Fixture::new("readings", |workspace| {
        let mut turns = Vec::new();
        for index in 0..3 {
            let file = workspace.join(format!("note-{index}.txt"));
            std::fs::write(&file, format!("content {index}")).expect("fixture file");
            turns.push(read_a_file(&file));
        }
        turns.push(ScriptedTurn::text("read three files"));
        turns
    });

    let report = fixture.run("read the three notes and answer").await;
    assert_eq!(report.tool_executions, 3, "{:?}", report.reason_codes);
    // No completion criterion was declared, so the fifth state is the right one here; the
    // assertions below are about the readings, not about the terminal.
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{:?}",
        report.reason_codes
    );

    let notes = fixture.display.notes(RUNNING_BUDGET_KIND);
    // **Reported when it matters, not every round.** A reading goes out once a ceiling is
    // half spent (or a shape ceiling has recorded a step it would stop on); an ordinary
    // short conversation stays silent, which another test pins
    // (`cache_identity::a_history_that_lost_a_record_is_reported_and_still_answered`:
    // "an ordinary conversation says nothing to the operator"). This fixture is built to
    // cross the half-way mark, so at least one reading must appear — and because the
    // threshold is a crossing rather than a per-round habit, one is a legitimate answer.
    assert!(
        !notes.is_empty(),
        "a turn that crossed half of its request ceiling has to say so: {notes:?}"
    );
    let readings: Vec<Value> = notes
        .iter()
        .map(|note| {
            serde_json::from_str(note).unwrap_or_else(|error| {
                panic!("a reading must be a JSON object a client can parse ({error}): {note:?}")
            })
        })
        .collect();

    println!(
        "P1-13 observed: {} readings, first={} last={}",
        readings.len(),
        readings.first().expect("a first reading"),
        readings.last().expect("a last reading")
    );

    // Every reading states the ceiling beside the usage, at the ceilings this turn really
    // ran under — a reading without its ceiling is the number the user cannot act on.
    for reading in &readings {
        assert_eq!(
            reading["maxModelRequests"], MAX_MODEL_REQUESTS,
            "the request ceiling must travel with the reading: {reading}"
        );
        assert_eq!(
            reading["maxWallClockMs"], MAX_WALL_CLOCK_MS,
            "the wall-clock ceiling must travel with the reading: {reading}"
        );
        // The three shape dimensions of `contracts/budget.md` §3–§5 are the ledger's own
        // reading, so they are present at every point, not only at a trigger.
        assert!(
            reading["progress"]["stallSteps"].is_u64(),
            "the stall reading must travel with the numbers: {reading}"
        );
        assert!(
            reading["progress"]["maxRepeats"].is_u64(),
            "the repeat reading must travel with the numbers: {reading}"
        );
        assert!(
            reading["progress"]["maxConsecutiveFailures"].is_u64(),
            "the failure-streak reading must travel with the numbers: {reading}"
        );
        assert!(
            reading["progress"]["triggered"].is_null(),
            "no shape ceiling fired on this turn: {reading}"
        );
    }

    // Monotonic, never decreasing: a running counter that goes backwards is a second source
    // for the same fact, which is exactly what this lane is not allowed to introduce.
    let series: Vec<(u64, u64, u64, u64)> = readings.iter().map(counters).collect();
    for pair in series.windows(2) {
        let (before, after) = (pair[0], pair[1]);
        assert!(
            after.0 >= before.0,
            "rounds went backwards: {before:?} then {after:?}"
        );
        assert!(
            after.1 >= before.1,
            "modelCalls went backwards: {before:?} then {after:?}"
        );
        assert!(
            after.2 >= before.2,
            "tokensSpent went backwards: {before:?} then {after:?}"
        );
        assert!(
            after.3 >= before.3,
            "wallClockUsedMs went backwards: {before:?} then {after:?}"
        );
    }

    // **Readable before the turn finished**, which is the whole point of a running reading:
    // the reading that crossed the half-way mark carries fewer requests than the turn ended
    // with, and every number it states is the turn's own count at that moment.
    let first = series.first().expect("a first reading");
    assert!(
        first.1 < report.model_calls || first.0 < report.rounds,
        "the first reading has to be taken *during* the turn, not after it: {first:?}          (the turn finished with {} requests over {} rounds)",
        report.model_calls,
        report.rounds
    );

    // The last reading and the closing report are about the same turn, so they agree.
    let closing = readings.last().expect("a last reading");
    assert_eq!(
        closing["modelCalls"], report.model_calls,
        "one source for the request count: {closing}"
    );
    assert_eq!(
        closing["rounds"], report.rounds,
        "one source for the round count: {closing}"
    );
    assert_eq!(
        closing["toolExecutions"], report.tool_executions,
        "one source for the dispatched-call count: {closing}"
    );

    fixture.cleanup();
}

/// P1-11: the terminal's first code is the **first** thing that went wrong, not the last.
///
/// The turn asks for an answer, gets an empty completion (one bounded retry), and then the
/// provider fails for good. Before this lane the terminal carried only `provider_error`,
/// which reads as "the turn went wrong at the end" — and the empty completion, the reason
/// the retry happened at all, was nowhere on the record.
#[tokio::test(flavor = "multi_thread")]
async fn a_failed_turn_puts_the_first_error_first() {
    let fixture = Fixture::new("first-error", |_workspace| {
        vec![
            // An empty completion: the first thing that went wrong.
            ScriptedTurn::text(""),
            // The retry, and this one ends the turn.
            ScriptedTurn::fail_with(
                ProviderErrorClass::QuotaExhausted,
                "the account's quota is spent",
            ),
        ]
    });

    let report = fixture.run("say something").await;
    let codes: Vec<String> = report
        .reason_codes
        .iter()
        .map(|code| code.code.clone())
        .collect();

    println!(
        "P1-11 observed: terminal={:?} codes={:?} firstDetail={:?} modelCalls={}",
        report.terminal_state, codes, report.reason_codes[0].detail, report.model_calls
    );

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "a turn whose provider refused is a failure: {codes:?}"
    );
    assert_eq!(
        codes,
        vec!["empty_response".to_string(), "provider_error".to_string()],
        "the first error leads and the one that ended the turn follows it: {codes:?}"
    );
    assert_eq!(
        codes.last().map(String::as_str),
        Some("provider_error"),
        "the code an old reader would have taken for the whole story is last, not first: \
         {codes:?}"
    );

    // L3: every code on a failed terminal carries a non-empty detail — and the first one's
    // detail is the words from the moment it happened, not a retro-fitted sentence.
    for code in &report.reason_codes {
        let detail = code.detail.as_deref().unwrap_or_default();
        assert!(
            !detail.trim().is_empty(),
            "every failed code must carry a detail: {codes:?}"
        );
    }
    let first_detail = report.reason_codes[0].detail.clone().unwrap_or_default();
    assert!(
        first_detail.contains("retry"),
        "the first error must say what happened first (an empty completion that was \
         retried), got {first_detail:?}"
    );
    assert_eq!(
        report.model_calls, 2,
        "the empty request and the retry: no third request"
    );

    // Same array, same order, in the durable record: the report and the terminal are one
    // producer, so a reader of either sees the same first error.
    let terminal = fixture.terminal();
    let durable: Vec<String> = terminal["reasonCodes"]
        .as_array()
        .expect("reasonCodes is an array")
        .iter()
        .map(|code| {
            code["code"]
                .as_str()
                .expect("a code is a string")
                .to_string()
        })
        .collect();
    assert_eq!(
        durable, codes,
        "the durable terminal must carry the same codes in the same order"
    );
    assert_eq!(
        terminal["reasonCodes"], report.terminal_event.payload["reasonCodes"],
        "the published event and the stored record are the same record"
    );

    fixture.cleanup();
}

/// Recovery must not refund the turn's budget: reopening the same store preserves the
/// complete usage ledger, and recovery itself makes no model call and re-runs no tool.
#[tokio::test(flavor = "multi_thread")]
async fn a_restart_preserves_the_durable_usage_ledger_without_replaying_work() {
    let fixture = Fixture::new("restart-budget", |workspace| {
        let mut turns = Vec::new();
        for index in 0..3 {
            let file = workspace.join(format!("note-{index}.txt"));
            std::fs::write(&file, format!("content {index}")).expect("fixture file");
            turns.push(read_a_file(&file));
        }
        turns.push(ScriptedTurn::text("read three files"));
        turns
    });
    let report = fixture.run("read the three notes and answer").await;
    let identity = fixture.identity.clone();
    let root = fixture.root.clone();
    let before = fixture
        .store
        .read_turn_terminal("session:s1", "branch:b1", Some(&report.turn_id))
        .expect("read the first terminal")
        .expect("the turn is settled")
        .payload;
    drop(fixture.store);

    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:loop-readout",
        2,
    ))
    .expect("the same store reopens");
    let recovery = recover(&store, &identity).expect("recovery completes");
    assert_eq!(recovery.model_calls, 0, "recovery never calls the model");
    assert_eq!(recovery.tool_reruns, 0, "recovery never replays a tool");
    let after = store
        .read_turn_terminal("session:s1", "branch:b1", Some(&report.turn_id))
        .expect("read the terminal after recovery")
        .expect("the terminal survives")
        .payload;
    assert_eq!(
        after["usage"], before["usage"],
        "the complete per-request usage ledger changed across restart"
    );
    assert_eq!(
        after["finalizationAttempts"], before["finalizationAttempts"],
        "finalization accounting changed across restart"
    );
    let _ = std::fs::remove_dir_all(root);
}
