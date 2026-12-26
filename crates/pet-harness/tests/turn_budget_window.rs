//! The turn's spend gate and the model's window are two different facts.
//!
//! The defects these tests pin, in the shape they appeared
//! (`evidence/45/D1-REAL-2026-11-13.md` §3d / §3f):
//!
//! - `BudgetConfig::token_ceiling` defaulted to the model's declared `contextWindow`.
//!   A turn pays for every request's prompt, so a gate equal to one window is spent
//!   after the first request or two: in a real run the turn ended at 8 960 tokens
//!   against an 8 000-token window while every single request had fit it easily. Two
//!   consequences, both observed: `context_compaction` was **0** in every real run
//!   (the fold trigger sits just under the window, so the gate always fired first),
//!   and the model never reached its answer — the turn "completed" on the artifacts
//!   verdict with an **empty** answer the user could not read.
//! - A cut could only land on a turn boundary (`next_fold` → `turn_boundary`), and one
//!   user intent is one turn: a single turn with many tool rounds had no foldable
//!   boundary at all, so the context grew past the window and the request was refused
//!   with `internal_error` instead of being compacted.
//! - The mechanical summary counted records and bytes only, so a fold that moved the
//!   user's own ask behind the cut lost the ask.
//!
//! The rules: the token gate is the turn's own spend ceiling and is not derived from
//! the window (`contracts/context.md` §7.3 adds it to the *independent* dimensions of
//! `contracts/budget.md`); a cut may land on any closed round boundary, never inside
//! a tool pair; a folded ask stays readable in the summary; and a turn with no answer
//! text either asks the model once, inside its budget, or says on the record that the
//! delivery is incomplete.

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};

use pet_kernel::event::{Category, EventEnvelope, TerminalState};
use pet_kernel::ports::{ModelLimits, PermissionMode};
use pet_kernel::{
    AcceptOutcome, CancelToken, DedupKey, Identity, IntentKind, VerifyMode, VerifySpec,
};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnReport, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

// ---------------------------------------------------------------------------
// Fixture
// ---------------------------------------------------------------------------

/// A window small enough that a handful of rounds does not fit it, and an output
/// ceiling that leaves the fold trigger just under the window.
///
/// The window is 16 384 tokens — a number **this fixture picks**, not a build-wide minimum
/// (N04 removed `MIN_SUPPORTED_CONTEXT_WINDOW` for exactly that reason). It has to be large
/// enough that the baseline prompt (base prompt, capability snapshot and tool declarations —
/// `contracts/context.md` §7.1's `toolSchemaTokens`) fits before the conversation does;
/// smaller than that and the fixture stops being "a window a small model would have" and
/// becomes "a window the prompt alone overflows". That refusal is its own test in
/// `engine.rs`, so here the subject is compaction and the fixture states a window that can
/// hold a conversation at all.
const SMALL_WINDOW: ModelLimits = ModelLimits {
    context_window: 16_384,
    max_output_tokens: 400,
};

/// How many write/read rounds the compaction fixtures run.
///
/// Measured, not chosen: one round costs about 1.1k prompt tokens (a 2 160-byte note
/// written and read back), so a dozen rounds at the floor window outgrow it with margin
/// even after the baseline prompt has grown. Six rounds used to be enough against the
/// old 6 000-token fixture; against a supported window they fit, and a fixture that fits
/// cannot show a fold.
const ROUNDS_THAT_OUTGROW_THE_WINDOW: usize = 12;

struct Layout {
    root: PathBuf,
    workspace: PathBuf,
}

impl Layout {
    fn new(label: &str) -> Layout {
        let root = std::env::temp_dir().join(format!(
            "pet-budget-window-{label}-{}-{}",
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
        "instance:budget-window",
        epoch,
        "backend:local-harness",
        "session:s1",
        "branch:b1",
    )
}

struct Fixture {
    layout: Layout,
    store: Store,
    provider: Arc<ScriptedProvider>,
    epoch: u64,
}

impl Fixture {
    /// The script is built from the fixture's own workspace, because the paths it
    /// writes have to be the ones the sandbox allows.
    fn new(label: &str, epoch: u64, build: impl FnOnce(&Path) -> Script) -> Fixture {
        let layout = Layout::new(label);
        let store = Store::open(StoreOptions::new(
            layout.root.join("store"),
            "profile:test",
            "instance:budget-window",
            epoch,
        ))
        .expect("store opens");
        let script = build(&layout.workspace);
        Fixture {
            layout,
            store,
            provider: Arc::new(ScriptedProvider::new(script)),
            epoch,
        }
    }

    /// The store is dropped first: on Windows an open SQLite handle keeps its files
    /// undeletable.
    fn cleanup(self) {
        let Fixture { layout, store, .. } = self;
        drop(store);
        let _ = std::fs::remove_dir_all(&layout.root);
    }

    fn runner(&self, tweak: impl FnOnce(&mut LoopConfig)) -> TurnRunner {
        let mut config = LoopConfig {
            provider_id: self.provider.script().provider_id.clone(),
            model_id: self.provider.script().model_id.clone(),
            // A write is an `ask`; the broker below is the human who allows it.
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        };
        tweak(&mut config);
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            pet_tools::registry(&self.layout.workspace),
            PolicyConfig::for_workspace(&display(&self.layout.workspace), 1)
                .journal_root(&display(&self.layout.root.join("store"))),
            Arc::new(ProcessVerifier::new()),
            config,
        )
    }

    fn control(&self) -> TurnControl {
        self.control_with(CancelToken::new())
    }

    fn control_with(&self, cancel: CancelToken) -> TurnControl {
        TurnControl {
            cancel,
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    /// A submission whose declared check is "this program exits 0": the artifacts are
    /// the files the model wrote, and the verifier is a separate process.
    fn request(&self, submission: &str, text: &str) -> TurnRequest {
        let argv: Vec<String> = if cfg!(windows) {
            ["cmd", "/c", "exit 0"]
        } else {
            ["sh", "-c", "exit 0"]
        }
        .iter()
        .map(|part| part.to_string())
        .collect();
        let spec = VerifySpec {
            mode: VerifyMode::Command,
            command: argv,
            cwd: self.layout.workspace.clone(),
            expect_exit_code: 0,
            expect_file: None,
            expect_digest: None,
            artifacts: Vec::new(),
        };
        let payload = json!({
            "text": text,
            "verification": {
                "command": spec.command,
                "cwd": display(&spec.cwd),
                "expectExitCode": 0,
            },
        });
        let turn_id = format!("turn:{}", submission.replace(':', "-"));
        let identity = identity(self.epoch).with_turn(&turn_id);
        let dedup = DedupKey::from_identity(&identity, submission);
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
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        };
        TurnRequest {
            identity,
            submission_id: submission.to_string(),
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: text.to_string(),
            verification: Some(spec),
            attachments: Vec::new(),
        }
    }

    async fn run(
        &self,
        submission: &str,
        text: &str,
        tweak: impl FnOnce(&mut LoopConfig),
    ) -> TurnReport {
        let request = self.request(submission, text);
        self.runner(tweak)
            .run_turn(request, self.control())
            .await
            .expect("the turn runs")
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
    }

    fn compactions(&self) -> Vec<EventEnvelope> {
        self.events()
            .into_iter()
            .filter(|event| event.category == Category::ContextCompaction)
            .collect()
    }

    fn deliveries(&self) -> Vec<Value> {
        self.events()
            .into_iter()
            .filter(|event| event.category == Category::Delivery)
            .map(|event| event.payload)
            .collect()
    }

    /// The summary text of the newest cut, read from the blob its record points at.
    fn summary_texts(&self) -> Vec<String> {
        let mut texts = Vec::new();
        for event in self.compactions() {
            let digest = event.payload["summaryRef"]["digest"]
                .as_str()
                .expect("summaryRef digest");
            let bytes = self.store.get_blob(digest).expect("summary blob");
            let document: Value = serde_json::from_slice(&bytes).expect("summary document");
            texts.push(document["text"].as_str().unwrap_or_default().to_string());
        }
        texts
    }
}

fn allow_budget(config: &mut LoopConfig) {
    // Nothing beyond the model's own declarations: this is the case that used to make
    // the spend gate equal one window.
    config.budget.max_tokens = None;
}

/// `rounds` tool rounds that each write and read back a file big enough to grow the
/// prompt, then one answer.
fn tool_rounds(rounds: usize, workspace: &Path) -> Script {
    let mut turns = Vec::new();
    for index in 0..rounds {
        let path = workspace.join(format!("note{index}.txt"));
        turns.push(ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({
                "path": display(&path),
                "content": format!("thread {index} ").repeat(240),
            }),
            delay_ms: None,
        }]));
        turns.push(ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.read".to_string(),
            arguments: json!({"path": display(&path)}),
            delay_ms: None,
        }]));
    }
    turns.push(ScriptedTurn::text(
        "all rounds done: note0..noteN were written",
    ));
    let mut script = Script::new(turns).with_limits(SMALL_WINDOW);
    // Every request costs real tokens, so a turn that is allowed to work spends more
    // than one window.
    for turn in script.turns.iter_mut() {
        turn.input_tokens = None;
        turn.output_tokens = None;
    }
    script
}

// ---------------------------------------------------------------------------
// 1. The spend gate is the turn's, not the window
// ---------------------------------------------------------------------------

/// A dozen requests each fit the window; their prompts together do not. The turn must
/// still finish — the ceiling that binds it is its own, not the size of one context.
#[tokio::test(flavor = "multi_thread")]
async fn a_turn_may_spend_more_than_one_window_without_being_stopped() {
    let fixture = Fixture::new("spend", 1, |workspace| {
        tool_rounds(ROUNDS_THAT_OUTGROW_THE_WINDOW, workspace)
    });
    let report = fixture
        .run(
            "submission:spend",
            "write three notes and read them back",
            allow_budget,
        )
        .await;

    // The premise, machine-checked: if the turn spent less than two windows there is
    // nothing for a window-sized gate to do, and the two assertions below would pass
    // without testing anything. Raise the round count rather than drop this.
    let spend = report.tokens_measured + report.tokens_estimated;
    assert!(
        spend > SMALL_WINDOW.context_window * 2,
        "the fixture no longer outgrows the window: it spent {spend} tokens against a {} \
         token window, so a gate equal to one window would not be exercised",
        SMALL_WINDOW.context_window
    );
    assert_ne!(
        report.terminal_state,
        TerminalState::BudgetExhausted,
        "a turn whose every request fit the window was stopped by a gate equal to it: {:?} \
         (measured {}, estimated {})",
        report.reason_codes,
        report.tokens_measured,
        report.tokens_estimated
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "the artifacts passed the independent verifier: {:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "all rounds done: note0..noteN were written");
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 2. Compaction happens inside one turn, before the window is overflowed
// ---------------------------------------------------------------------------

/// One user turn, many tool rounds: the context outgrows the window while the turn is
/// still running. Without a foldable boundary the request is refused with
/// `internal_error`; with one it is compacted and the turn goes on.
#[tokio::test(flavor = "multi_thread")]
async fn a_single_turn_compacts_inside_the_turn_before_it_overflows() {
    let fixture = Fixture::new("in-turn", 1, |workspace| {
        tool_rounds(ROUNDS_THAT_OUTGROW_THE_WINDOW, workspace)
    });
    let report = fixture
        .run(
            "submission:in-turn",
            "write three notes and read them back",
            allow_budget,
        )
        .await;

    let codes: Vec<&str> = report
        .reason_codes
        .iter()
        .map(|code| code.code.as_str())
        .collect();
    assert!(
        !codes.contains(&"internal_error"),
        "the prompt was refused instead of compacted: {:?}",
        report.reason_codes
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "a long single turn must finish inside its declared window: {:?}",
        report.reason_codes
    );
    let compactions = fixture.compactions();
    assert!(
        !compactions.is_empty(),
        "the assembled context exceeded the window and no cut was recorded ({} events, {} \
         requests)",
        fixture.events().len(),
        report.model_calls
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 3. A folded ask stays readable
// ---------------------------------------------------------------------------

/// What a cut must never lose: what the user asked for. The summary is mechanical —
/// no model call, no paraphrase — so the ask is quoted, bounded, and the bulk (tool
/// output) is what gets folded.
#[tokio::test(flavor = "multi_thread")]
async fn the_summary_keeps_the_ask_that_was_folded() {
    let fixture = Fixture::new("ask", 1, |workspace| {
        tool_rounds(ROUNDS_THAT_OUTGROW_THE_WINDOW, workspace)
    });
    let ask = "write three notes, keep every path inside the workspace, and report back";
    let report = fixture.run("submission:ask", ask, allow_budget).await;
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    let summaries = fixture.summary_texts();
    assert!(!summaries.is_empty(), "no cut was recorded");
    let newest = summaries.last().expect("newest summary");
    assert!(
        newest.contains(ask),
        "the summary dropped the user's own ask, so a fold loses the task itself: {newest}"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 4. An answer that arrived before the ceiling is not thrown away
// ---------------------------------------------------------------------------

/// The model answered and the same round crossed the gate. The answer is the turn's
/// delivery; a terminal that drops it hands the user an empty body.
#[tokio::test(flavor = "multi_thread")]
async fn the_answer_that_arrived_before_the_ceiling_is_delivered() {
    let fixture = Fixture::new("kept-answer", 1, |workspace| {
        let target = workspace.join("report.txt");
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({"path": display(&target), "content": "quarterly report body"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("the report is written"),
        ])
        .with_limits(SMALL_WINDOW)
    });
    let report = fixture
        .run("submission:kept-answer", "write the report", |config| {
            // Two requests' worth of prompt against a one-request gate: the shape of
            // the real incident, where the work was on disk and the answer had arrived
            // on the round the gate fired.
            config.budget.max_tokens = Some(4_000);
        })
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(
        report.answer, "the report is written",
        "the model's answer was thrown away by the terminal that followed it"
    );
    let deliveries = fixture.deliveries();
    assert_eq!(deliveries.len(), 1);
    assert_eq!(
        deliveries[0]["partial"],
        json!(false),
        "an answer was delivered and verified: {:?}",
        deliveries[0]
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 5. No answer text is not a plain verified completion
// ---------------------------------------------------------------------------

/// Two tool rounds and a turn that never answers: the model used its whole request
/// budget on tool calls. The files pass the verifier, so the turn is a real
/// completion of the *work* — but it delivered no words, and the record has to say so
/// instead of reading as a normal finish.
#[tokio::test(flavor = "multi_thread")]
async fn a_verified_turn_with_no_answer_is_delivered_as_incomplete() {
    let fixture = Fixture::new("no-answer", 1, |workspace| {
        let first = workspace.join("a.txt");
        let second = workspace.join("b.txt");
        let mut script = Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({"path": display(&first), "content": "first"}),
                delay_ms: None,
            }]),
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({"path": display(&second), "content": "second"}),
                delay_ms: None,
            }]),
            // What the wrap-up request is served: the model still says nothing.
            ScriptedTurn::text(""),
        ])
        .with_limits(SMALL_WINDOW);
        for turn in script.turns.iter_mut() {
            turn.input_tokens = Some(10);
            turn.output_tokens = Some(10);
        }
        script
    });
    let report = fixture
        .run("submission:no-answer", "write two files", |config| {
            // The model spent its whole request budget on tool calls. The one wrap-up
            // request is the single delivery request allowed past that ceiling
            // (D4.5-A4): it is bounded, and the record counts it.
            config.budget.max_model_requests = Some(2);
        })
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "the artifacts did pass the independent verifier: {:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "", "the model never answered");
    assert_eq!(
        fixture.provider.call_count(),
        3,
        "two work requests and at most one wrap-up request, never a second attempt"
    );
    let last = fixture.provider.last_request().expect("a request");
    assert!(
        last.tools.is_empty(),
        "a wrap-up may not offer tools: the work is over, only the answer is missing"
    );
    assert_eq!(report.request_usage.len(), 3, "every request is booked");

    let detail = report.reason_codes[0].detail.clone().unwrap_or_default();
    assert!(
        detail.contains("no answer") || detail.contains("no user-visible answer"),
        "the verified completion must state that it delivered no answer: {detail}"
    );
    let deliveries = fixture.deliveries();
    assert_eq!(deliveries.len(), 1);
    assert_eq!(
        deliveries[0]["partial"],
        json!(true),
        "an empty delivery is not a verified-complete delivery: {:?}",
        deliveries[0]
    );
    let pending = deliveries[0]["pendingItems"]
        .as_array()
        .expect("pendingItems");
    assert!(
        pending
            .iter()
            .any(|item| item.as_str().unwrap_or_default().contains("answer")),
        "the delivery must name what is missing: {:?}",
        pending
    );
    fixture.cleanup();
}

/// The same shape with one request of room left: the turn asks the model once for the
/// answer it never gave, with the tools withheld, and delivers what comes back.
#[tokio::test(flavor = "multi_thread")]
async fn a_verified_turn_with_no_answer_asks_for_one_wrap_up() {
    let fixture = Fixture::new("wrap-up", 1, |workspace| {
        let first = workspace.join("a.txt");
        let mut script = Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({"path": display(&first), "content": "first"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("wrote a.txt; nothing else was needed"),
        ])
        .with_limits(SMALL_WINDOW);
        for turn in script.turns.iter_mut() {
            turn.input_tokens = Some(10);
            turn.output_tokens = Some(10);
        }
        script
    });
    let report = fixture
        .run("submission:wrap-up", "write a.txt", |config| {
            // The token gate fires after the first round, with requests to spare.
            config.budget.max_tokens = Some(15);
            config.budget.max_model_requests = Some(4);
        })
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(
        report.answer, "wrote a.txt; nothing else was needed",
        "the wrap-up answer was not delivered: {:?}",
        report.reason_codes
    );
    let last = fixture.provider.last_request().expect("a request was made");
    assert!(
        last.tools.is_empty(),
        "a wrap-up may not offer tools: the work is over, only the answer is missing"
    );
    let deliveries = fixture.deliveries();
    assert_eq!(
        deliveries[0]["partial"],
        json!(false),
        "{:?}",
        deliveries[0]
    );
    fixture.cleanup();
}

/// A cancel that lands while the wrap-up request is in flight.
///
/// Two rules meet here: nothing may run after a cancel (no verification command, no
/// completion), and a cancelled turn carries **no** finalization attempt (rule F8). The
/// wrap-up is the one request this loop makes after a budget trigger, so it is exactly
/// where a late cancel would otherwise leave `finalizationAttempts > 0` on a cancelled
/// record and a verified completion behind the user's back.
#[tokio::test(flavor = "multi_thread")]
async fn a_cancel_during_the_wrap_up_settles_as_cancelled_and_claims_nothing() {
    let fixture = Fixture::new("wrap-up-cancel", 1, |workspace| {
        let target = workspace.join("a.txt");
        let mut script = Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({"path": display(&target), "content": "first"}),
                delay_ms: None,
            }]),
            // The answer the wrap-up would have delivered, slow enough to cancel into.
            ScriptedTurn {
                delay_ms: Some(2_000),
                ..ScriptedTurn::text("late answer")
            },
        ])
        .with_limits(SMALL_WINDOW);
        for turn in script.turns.iter_mut() {
            turn.input_tokens = Some(10);
            turn.output_tokens = Some(10);
        }
        script
    });
    let cancel = CancelToken::new();
    let token = cancel.clone();
    tokio::spawn(async move {
        tokio::time::sleep(Duration::from_millis(300)).await;
        token.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
    });
    let report = fixture
        .runner(|config| {
            // Fire the spend gate on the first round, with requests to spare: the
            // wrap-up is exactly what follows.
            config.budget.max_tokens = Some(15);
            config.budget.max_model_requests = Some(4);
        })
        .run_turn(
            fixture.request("submission:wrap-up-cancel", "write a.txt"),
            fixture.control_with(cancel),
        )
        .await
        .expect("the turn ends");

    assert_eq!(
        report.terminal_state,
        TerminalState::Cancelled,
        "a cancel during the wrap-up must settle as cancelled: {:?}",
        report.reason_codes
    );
    assert_eq!(
        report.reason_codes[0].code, "user_cancelled",
        "{:?}",
        report.reason_codes
    );
    assert_eq!(
        report.finalization_attempts, 0,
        "a cancelled turn carries no finalization attempt (rule F8)"
    );
    assert_eq!(
        report.verification_id, None,
        "nothing runs after a cancel, the verifier included"
    );
    fixture.cleanup();
}
