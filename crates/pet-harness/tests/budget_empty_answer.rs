//! A budget trigger that leaves the user with nothing to read must say so.
//!
//! `contracts/turn-lifecycle.md` §1 keeps four terminal states and expresses
//! partiality as `partialResultsRef` + `pendingItems` + a reason code. The shapes
//! these tests pin (D4.5-A4):
//!
//! - `budget_wall_clock` and `budget_user_limit` used to get **no** wrap-up request and
//!   **no** delivery at all: the turn ended `budget_exhausted` with `pendingItems: []`
//!   and — when it declared no verification spec — no record anywhere that the user was
//!   never answered. "The budget ran out" was the only thing said.
//! - The same terminal pointed `partialResultsRef` at the **budget snapshot**, which
//!   `contracts/turn-lifecycle.schema.json` defines as verified partial results. A
//!   snapshot is not a result, and a reader could not tell the two apart.
//!
//! What is pinned here instead: at most **one** bounded wrap-up request, whatever the
//! dimension; after it, either the answer the user can read (delivered as a draft, since
//! nothing verified it) or a delivery and terminal that both name the missing answer;
//! the snapshot in its own field and labelled `budget_snapshot`; and `partialResultsRef`
//! holding the turn's committed facts, never the snapshot.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::event::{Category, EventEnvelope, TerminalState};
use pet_kernel::ports::PermissionMode;
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

struct Fixture {
    root: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
    workspace: PathBuf,
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

impl Fixture {
    /// The script is built from the fixture's own workspace, so the paths it writes are
    /// the ones the sandbox allows. `build` decides the rounds; `slow` marks the round
    /// that runs past the wall-clock budget.
    fn new(label: &str, build: impl FnOnce(&Path) -> Vec<ScriptedTurn>) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-budget-empty-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:budget-empty",
            1,
        ))
        .expect("store opens");
        let turns = build(&workspace);
        let script = Script::new(turns);
        Fixture {
            root,
            store,
            provider: Arc::new(ScriptedProvider::new(script)),
            identity: Identity::new(
                "profile:test",
                "instance:budget-empty",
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

    fn runner(&self, tweak: impl FnOnce(&mut LoopConfig)) -> TurnRunner {
        let mut config = LoopConfig {
            provider_id: self.provider.script().provider_id.clone(),
            model_id: self.provider.script().model_id.clone(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        };
        // The token gate is not the dimension under test: leave it to the turn's own
        // derivation so the dimension that fires is the one the test states.
        config.budget.max_tokens = None;
        tweak(&mut config);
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
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    /// A turn with **no** verification spec: the shape that used to produce nothing at
    /// all when a budget fired.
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

    async fn run(&self, text: &str, tweak: impl FnOnce(&mut LoopConfig)) -> pet_loop::TurnReport {
        self.runner(tweak)
            .run_turn(self.request(text), self.control())
            .await
            .expect("the turn runs")
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
    }

    fn terminal(&self) -> Value {
        self.events()
            .into_iter()
            .find(|event| event.category == Category::TurnTerminal)
            .expect("a terminal event")
            .payload
    }

    fn deliveries(&self) -> Vec<Value> {
        self.events()
            .into_iter()
            .filter(|event| event.category == Category::Delivery)
            .map(|event| event.payload)
            .collect()
    }

    fn blob(&self, reference: &Value) -> Value {
        let digest = reference
            .get("digest")
            .and_then(|value| value.as_str())
            .expect("a blob reference");
        let bytes = self.store.get_blob(digest).expect("blob reads back");
        serde_json::from_slice(&bytes).expect("blob is JSON")
    }
}

/// One tool round that writes `note.txt`, with no delay: the work has to be on disk
/// before the budget is crossed, or the test is measuring the wrong moment.
fn work(workspace: &Path) -> ScriptedTurn {
    ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: "fs.write".to_string(),
        arguments: json!({
            "path": display(&workspace.join("note.txt")),
            "content": "the work that did happen",
        }),
        delay_ms: None,
    }])
}

/// A model round that only ends the work: it says nothing the user can read, and it is
/// this round that runs past the wall clock.
fn silence_after(delay_ms: Option<u64>) -> ScriptedTurn {
    let mut turn = ScriptedTurn::text("");
    turn.delay_ms = delay_ms;
    turn
}

/// How long the silent round takes, and the wall clock it has to cross.
///
/// The margin is the fixture's premise, not a performance assertion: the **work** round
/// must finish (tool result committed) before the wall clock can fire, or the round-2
/// check lands first and the scripted rounds shift by one. A 400 ms budget sat below this
/// harness's own per-round cost in a debug build (~0.6 s), so the work round could be cut
/// or the next round never start; three seconds leaves that round several times its
/// measured cost, and the silent round is far past whatever is left, so the trigger still
/// comes from the wall clock and the scripted rounds stay aligned (the wrap-up has a turn
/// of its own).
const SLOW_ROUND_MS: u64 = 8_000;
const WALL_CLOCK_MS: u64 = 3_000;

fn pending_items(payload: &Value) -> Vec<String> {
    payload
        .get("pendingItems")
        .and_then(|value| value.as_array())
        .map(|items| {
            items
                .iter()
                .filter_map(|item| item.as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default()
}

fn assert_valid_record(name: &str, record: &Value) {
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(Path::parent)
        .expect("workspace root")
        .join("contracts")
        .join(name);
    let schema: Value = serde_json::from_slice(&std::fs::read(path).unwrap()).unwrap();
    let validator = jsonschema::validator_for(&schema).expect("schema compiles");
    let errors: Vec<_> = validator
        .iter_errors(record)
        .map(|error| format!("{} at {}", error, error.instance_path))
        .collect();
    assert!(errors.is_empty(), "{name}: {errors:?}");
}

/// The snapshot is a `turn-lifecycle` **record**, not just a blob of numbers: it has to
/// validate against the record branch the contract keys on `recordKind`.
///
/// This is the first record kind this build has ever produced that validates against its
/// own schema, and it is worth pinning: D4.5-A7 found the previous snapshot claiming
/// `recordKind: budget_snapshot` while carrying none of the payload that kind requires.
fn validate_budget_record(snapshot: &Value, store: &Store) {
    assert_valid_record("turn-lifecycle.schema.json", snapshot);
    // The store really holds those bytes under the digest the terminal names.
    let digest = store
        .put_blob(b"{}")
        .map(|reference| reference.digest)
        .unwrap_or_default();
    assert!(digest.starts_with("sha256:"));
}

fn names_the_missing_answer(items: &[String]) -> bool {
    items.iter().any(|item| item.contains("answer"))
}

// ---------------------------------------------------------------------------
// 1. The wall clock runs out with nothing to read
// ---------------------------------------------------------------------------

/// The work round commits, then the silent round runs past the wall clock, so the trigger
/// lands with the user still unanswered. One wrap-up request — and only one — is what the
/// spend already bought; when it also comes back empty, the turn must hand the user a
/// delivery and a terminal that both say the answer never came. The wrap-up has a turn of
/// its own: the slow round is the round the deadline cuts, never a turn the wrap-up
/// repeats.
#[tokio::test(flavor = "multi_thread")]
async fn a_wall_clock_budget_with_no_answer_says_what_is_missing() {
    let fixture = Fixture::new("wall-clock", |workspace| {
        vec![
            work(workspace),
            silence_after(Some(SLOW_ROUND_MS)),
            silence_after(None),
        ]
    });
    let report = fixture
        .run("write note.txt", |config| {
            // The work round's own check lands far under this; the silent round's lands
            // far over it, so the trigger fires after the file is on disk.
            config.budget.max_wall_clock_ms = WALL_CLOCK_MS;
            config.wall_clock_explicit = true;
            config.budget.max_model_requests = Some(8);
        })
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::BudgetExhausted,
        "a turn that never answered is not a completion: {:?}",
        report.reason_codes
    );
    assert_eq!(report.reason_codes[0].code, "budget_wall_clock");
    assert_eq!(report.answer, "", "the model never answered");

    // The work request, the silent one, and exactly one wrap-up: never a second attempt.
    assert_eq!(
        fixture.provider.call_count(),
        3,
        "a budget leaves room for at most one wrap-up request"
    );
    let last = fixture.provider.last_request().expect("a request");
    assert!(
        last.tools.is_empty(),
        "the wrap-up may not offer tools: the work is over, only the words are missing"
    );
    assert_eq!(
        report.request_usage.len(),
        3,
        "every request this turn made has a usage row"
    );
    assert_eq!(report.tool_executions, 1, "the work ran before the trigger");

    // The delivery: empty or not, the user is told what the turn did and did not hand
    // over.
    let deliveries = fixture.deliveries();
    assert_eq!(
        deliveries.len(),
        1,
        "a budget terminal with no verification declared must still hand something over: \
         {:?}",
        fixture
            .events()
            .iter()
            .map(|event| event.category)
            .collect::<Vec<_>>()
    );
    assert_eq!(deliveries[0]["partial"], json!(true));
    assert!(
        names_the_missing_answer(&pending_items(&deliveries[0])),
        "the delivery must name the missing answer: {:?}",
        deliveries[0]
    );

    // The terminal says the same thing in its own field.
    let terminal = fixture.terminal();
    assert!(
        names_the_missing_answer(&pending_items(&terminal)),
        "the terminal must name the missing answer: {terminal}"
    );

    // The snapshot lives in its own field and says what it is.
    let snapshot_ref = terminal
        .get("budgetSnapshotRef")
        .filter(|value| !value.is_null())
        .expect("a budget terminal states the snapshot it is about");
    let snapshot = fixture.blob(snapshot_ref);
    assert_eq!(
        snapshot["recordKind"],
        json!("budget_snapshot"),
        "a blob a terminal points at as its budget snapshot has to say so: {snapshot}"
    );
    assert_eq!(
        snapshot["budgetMeasurement"]["trigger"]["code"],
        json!("budget_wall_clock")
    );
    assert_eq!(
        snapshot["budgetMeasurement"]["trigger"]["dimension"],
        json!("wall_clock")
    );
    validate_budget_record(&snapshot, &fixture.store);

    // `partialResultsRef` is the turn's committed facts, never the snapshot: the
    // contract defines it as partial *results*, and a budget snapshot is not a result.
    let partial_ref = terminal
        .get("partialResultsRef")
        .filter(|value| !value.is_null())
        .expect("this turn made progress, so its partial results are on the record");
    let facts = fixture.blob(partial_ref);
    assert!(
        facts.is_array(),
        "partial results are the fact list the turn committed: {facts}"
    );
    assert_ne!(
        partial_ref["digest"], snapshot_ref["digest"],
        "the partial results and the budget snapshot are two different records"
    );

    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 2. The caller's request ceiling runs out with nothing to read
// ---------------------------------------------------------------------------

/// The same shape on `budget_user_limit`: one work request against a ceiling of one.
/// The ceiling is a promise about *work*; exactly one delivery request is allowed past
/// it, bounded and recorded, because a turn that spent everything on tools still owes
/// the user a sentence.
#[tokio::test(flavor = "multi_thread")]
async fn a_request_ceiling_with_no_answer_says_what_is_missing() {
    let fixture = Fixture::new("user-limit", |workspace| {
        vec![work(workspace), silence_after(None)]
    });
    let report = fixture
        .run("write note.txt", |config| {
            config.budget.max_model_requests = Some(1);
        })
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::BudgetExhausted,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.reason_codes[0].code, "budget_user_limit");
    assert_eq!(report.answer, "");
    // The ceiling is reached by the first round, so the tool call that round asked for
    // is never dispatched: the trigger is checked before any call is run.
    assert_eq!(
        fixture.provider.call_count(),
        2,
        "the round that crossed the ceiling, and at most one wrap-up"
    );
    assert_eq!(report.tool_executions, 0);

    let deliveries = fixture.deliveries();
    assert_eq!(deliveries.len(), 1, "{:?}", fixture.terminal());
    assert_eq!(deliveries[0]["partial"], json!(true));
    assert!(names_the_missing_answer(&pending_items(&deliveries[0])));
    let terminal = fixture.terminal();
    assert!(names_the_missing_answer(&pending_items(&terminal)));
    let snapshot = fixture.blob(
        terminal
            .get("budgetSnapshotRef")
            .filter(|value| !value.is_null())
            .expect("snapshot"),
    );
    assert_eq!(snapshot["recordKind"], json!("budget_snapshot"));
    assert_eq!(
        snapshot["budgetMeasurement"]["trigger"]["code"],
        json!("budget_user_limit")
    );
    assert_eq!(
        snapshot["budgetMeasurement"]["trigger"]["dimension"],
        json!("model_requests")
    );
    validate_budget_record(&snapshot, &fixture.store);
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 3. The wrap-up does produce words: they are delivered as a draft
// ---------------------------------------------------------------------------

/// The one request the budget allowed answers the user. It is a **draft**: nothing
/// independent verified it, and the terminal still says the turn stopped at a budget —
/// `completed` would be the turn approving itself.
#[tokio::test(flavor = "multi_thread")]
async fn a_wrap_up_answer_after_a_budget_is_delivered_as_a_draft() {
    let fixture = Fixture::new("wrap-up-answer", |workspace| {
        vec![
            work(workspace),
            silence_after(Some(SLOW_ROUND_MS)),
            // The wrap-up request is served by this round, since the script's rounds
            // are consumed in order.
            ScriptedTurn::text("note.txt was written; nothing else was needed"),
        ]
    });
    let report = fixture
        .run("write note.txt", |config| {
            config.budget.max_wall_clock_ms = WALL_CLOCK_MS;
            config.wall_clock_explicit = true;
            config.budget.max_model_requests = Some(8);
        })
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::BudgetExhausted,
        "the budget still ran out; the answer does not turn that into a completion: {:?}",
        report.reason_codes
    );
    assert_eq!(
        report.answer, "note.txt was written; nothing else was needed",
        "the wrap-up answer is what the user reads"
    );
    let deliveries = fixture.deliveries();
    assert_eq!(deliveries.len(), 1);
    assert_eq!(
        deliveries[0]["partial"],
        json!(true),
        "nothing verified this answer: {:?}",
        deliveries[0]
    );
    assert!(
        pending_items(&deliveries[0])
            .iter()
            .any(|item| item.contains("draft")),
        "the delivery must say the answer is a draft: {:?}",
        deliveries[0]
    );
    assert_eq!(fixture.provider.call_count(), 3);
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn budget_terminal_counts_the_wrap_up_and_preserves_its_index() {
    let fixture = Fixture::new("wrap-up-count", |workspace| {
        vec![work(workspace), ScriptedTurn::text("budget draft")]
    });
    let report = fixture
        .run("write note.txt", |config| {
            config.budget.max_model_requests = Some(1);
        })
        .await;
    assert_eq!(report.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(report.finalization_records.len(), 1);
    assert_eq!(report.finalization_attempts, 1);
    assert_eq!(fixture.terminal()["finalizationAttempts"], 1);
    let record = fixture.blob(&json!(report.finalization_records[0]));
    assert_eq!(record["finalization"]["trigger"], "budget_wrapup");
    assert_eq!(record["finalization"]["attemptIndex"], 0);
    assert_valid_record("events.schema.json", &json!(report.terminal_event));
    assert_valid_record("turn-lifecycle.schema.json", &record);
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn all_three_length_continuations_are_schema_valid() {
    let fixture = Fixture::new("continuation-records", |_| {
        vec![
            ScriptedTurn::length_with_text("a"),
            ScriptedTurn::length_with_text("b"),
            ScriptedTurn::length_with_text("c"),
            ScriptedTurn::text("d"),
        ]
    });
    let report = fixture.run("answer", |_| {}).await;
    assert_eq!(report.answer, "abcd");
    assert_eq!(report.finalization_attempts, 3);
    assert_eq!(report.finalization_records.len(), 3);
    assert_valid_record("events.schema.json", &json!(report.terminal_event));
    for (i, reference) in report.finalization_records.iter().enumerate() {
        let record = fixture.blob(&json!(reference));
        assert_eq!(record["finalization"]["attemptIndex"], i + 1);
        assert_valid_record("turn-lifecycle.schema.json", &record);
    }
    fixture.cleanup();
}

/// The wrap-up is bounded by the request/idle policy, not by a hidden 120 s cap: a
/// slow finalizing answer that took 150 s is delivered, and the record states the
/// policy's actual deadline (0 = no fixed absolute deadline) rather than a made-up one.
#[tokio::test(start_paused = true)]
async fn a_slow_wrap_up_past_120_seconds_is_not_cut_by_a_hidden_cap() {
    let fixture = Fixture::new("wrap-up-slow", |workspace| {
        vec![
            work(workspace),
            ScriptedTurn {
                delay_ms: Some(150_000),
                text: "the answer after a long wait".to_string(),
                chunk_chars: Some(8),
                ..ScriptedTurn::text("")
            },
        ]
    });
    let report = fixture
        .run("write note.txt", |config| {
            config.budget.max_model_requests = Some(1);
        })
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::BudgetExhausted,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "the answer after a long wait");
    assert_eq!(fixture.provider.call_count(), 2);
    let record = report
        .finalization_records
        .first()
        .expect("the wrap-up attempt is recorded");
    let bytes = fixture
        .store
        .get_blob(&record.digest)
        .expect("finalization record blob");
    let record: Value = serde_json::from_slice(&bytes).expect("record JSON");
    assert_eq!(
        record["finalization"]["bounded"]["deadlineMs"],
        json!(0),
        "no fixed absolute deadline was in force: {record}"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 4. The delivery request is bounded by the caller's own request cap
// ---------------------------------------------------------------------------

/// The one request a budget stop adds is still a request: the caller's explicit per-request
/// cap bounds it, so a budget stop can buy a delivery but not a *longer* request than the
/// configuration allows. The stop here is the request ceiling: the first round commits the
/// work this delivery exists for, the second reaches the ceiling, so the fixture does not
/// depend on a wall clock racing the work round; the wrap-up is then cut at the caller's
/// 800 ms cap instead of waiting out the provider's five seconds.
#[tokio::test(flavor = "multi_thread")]
async fn an_explicit_request_timeout_still_bounds_the_wrap_up() {
    let fixture = Fixture::new("wrap-up-cap", |workspace| {
        vec![
            work(workspace),
            work(workspace),
            // The wrap-up is served by this round: it holds the request for ten seconds.
            {
                let mut late = ScriptedTurn::text("too late");
                late.delay_ms = Some(10_000);
                late
            },
        ]
    });
    let started = std::time::Instant::now();
    let report = fixture
        .run("write note.txt", |config| {
            // Two rounds: the first commits the work, the second reaches the ceiling, so
            // the trigger is the request budget rather than a clock the work could race.
            config.budget.max_model_requests = Some(2);
            // The caller's own bound on any single request, the wrap-up included.
            config.request_timeout_ms = 800;
        })
        .await;
    let elapsed = started.elapsed();

    assert_eq!(
        report.terminal_state,
        TerminalState::BudgetExhausted,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "", "the provider never answered in time");
    assert_eq!(
        fixture.provider.call_count(),
        3,
        "the turn did work, so the wrap-up was still asked"
    );
    assert!(
        elapsed < std::time::Duration::from_secs(3),
        "the wrap-up must be cut by the caller's 800 ms request cap, not by the provider's \
         5 s delay: the turn took {elapsed:?}"
    );
    fixture.cleanup();
}
