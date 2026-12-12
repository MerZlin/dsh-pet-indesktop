//! A turn nothing could judge must say so, and must not be reported as a turn that
//! failed.
//!
//! Before D4.5-A8 the record had no third answer. `contracts/turn-lifecycle.md` §1
//! closes the terminal set at four states and expresses partiality with
//! `partialResultsRef` + `pendingItems` + a reason code, but the failed reason set
//! (`REASON_CODES_FAILED`) had exactly one verification code — `verification_failed` —
//! and four different facts all landed on it:
//!
//! 1. the submission named no verification at all;
//! 2. the check named a program that does not exist;
//! 3. the environment could not be reproduced;
//! 4. the verifier itself overran its deadline or exceeded its capture.
//!
//! Only one of those is "the work did not meet the criterion". The other three are
//! "nothing judged the work", and reporting them as the first is a false failure: the
//! user is told their answer was rejected when in fact it was never examined. This
//! test file pins the distinction, and it pins that the distinction is *additive*:
//! a check that really judged the work still ends `verification_failed`, and a check
//! that really passed still ends `completed·completed_verified` with the same
//! delivery shape as before.
//!
//! Every case here also pins the delivery half of the contract: a turn that ends
//! without a verdict hands the user a draft (`partial: true`) plus `pendingItems`
//! naming the criterion that is missing — never a silent `failed` with the answer
//! dropped on the floor (which is what `finish_failed` used to write).

use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_kernel::event::{Category, EventEnvelope, TerminalState};
use pet_kernel::ports::{
    BoxFut, PermissionMode, VerificationOutcome, Verifier, VerifyContext, VerifySpec,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

// ---------------------------------------------------------------------------
// Fixture
// ---------------------------------------------------------------------------

struct Layout {
    root: PathBuf,
    workspace: PathBuf,
    file: PathBuf,
}

impl Layout {
    fn new(label: &str) -> Layout {
        let root = std::env::temp_dir().join(format!(
            "pet-inconclusive-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        Layout {
            file: workspace.join("report.txt"),
            workspace,
            root,
        }
    }
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn write_call(path: &Path, content: &str) -> ScriptedToolCall {
    ScriptedToolCall {
        name: "fs.write".to_string(),
        arguments: json!({"path": display(path), "content": content}),
        delay_ms: None,
    }
}

/// The process verifier, wrapped so a test can choose its deadline and count runs.
struct RecordingVerifier {
    inner: ProcessVerifier,
    runs: AtomicU64,
}

impl RecordingVerifier {
    fn new() -> RecordingVerifier {
        RecordingVerifier {
            inner: ProcessVerifier::new(),
            runs: AtomicU64::new(0),
        }
    }

    fn with_timeout_ms(timeout_ms: u64) -> RecordingVerifier {
        RecordingVerifier {
            inner: ProcessVerifier::with_timeout_ms(timeout_ms),
            runs: AtomicU64::new(0),
        }
    }

    fn runs(&self) -> u64 {
        self.runs.load(Ordering::SeqCst)
    }
}

impl Verifier for RecordingVerifier {
    fn verify<'a>(&'a self, ctx: VerifyContext) -> BoxFut<'a, Result<VerificationOutcome, String>> {
        self.runs.fetch_add(1, Ordering::SeqCst);
        self.inner.verify(ctx)
    }
}

struct Fixture {
    layout: Layout,
    store: Store,
    provider: Arc<ScriptedProvider>,
    verifier: Arc<RecordingVerifier>,
    identity: Identity,
    tools: pet_kernel::ports::ToolRegistry,
}

impl Fixture {
    fn new(layout: Layout, script: Script) -> Fixture {
        Fixture::with_verifier(layout, script, RecordingVerifier::new())
    }

    fn with_verifier(layout: Layout, script: Script, verifier: RecordingVerifier) -> Fixture {
        let store = Store::open(StoreOptions::new(
            layout.root.join("store"),
            "profile:test",
            "instance:a8",
            1,
        ))
        .expect("store opens");
        let tools = pet_tools::registry(&layout.workspace);
        Fixture {
            layout,
            store,
            provider: Arc::new(ScriptedProvider::new(script)),
            verifier: Arc::new(verifier),
            identity: Identity::new(
                "profile:test",
                "instance:a8",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
            tools,
        }
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.layout.root);
    }

    fn runner(&self) -> TurnRunner {
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            self.tools.clone(),
            PolicyConfig::for_workspace(&display(&self.layout.workspace), 1)
                .journal_root(&display(&self.layout.root.join("store"))),
            self.verifier.clone(),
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

    /// The same runner, with a verifier chosen by the test (the "unreachable port" case
    /// has no process verifier to wrap).
    fn runner_with(&self, verifier: Arc<dyn Verifier>) -> TurnRunner {
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            self.tools.clone(),
            PolicyConfig::for_workspace(&display(&self.layout.workspace), 1)
                .journal_root(&display(&self.layout.root.join("store"))),
            verifier,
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

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    /// A submission with exactly this verification (or none when `verification` is
    /// `None`): the payload is recorded the way a real submission records it.
    fn request(&self, text: &str, verification: Option<Value>) -> TurnRequest {
        let payload = json!({"text": text, "verification": verification});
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
            verification: verification.map(|value| parse_spec(&value)),
            attachments: Vec::new(),
        }
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
    }

    fn of_category(&self, category: Category) -> Vec<EventEnvelope> {
        self.events()
            .into_iter()
            .filter(|event| event.category == category)
            .collect()
    }

    fn user_intents(&self) -> usize {
        self.of_category(Category::UserIntent).len()
    }

    fn delivery(&self) -> Value {
        let events = self.of_category(Category::Delivery);
        assert!(!events.is_empty(), "the turn wrote no delivery record");
        events.last().expect("delivery").payload.clone()
    }

    fn blob_text(&self, digest: &str) -> String {
        let bytes = self.store.get_blob(digest).expect("blob readable");
        String::from_utf8(bytes).expect("utf-8 answer")
    }
}

fn parse_spec(value: &Value) -> VerifySpec {
    VerifySpec {
        mode: pet_kernel::VerifyMode::Command,
        command: value
            .get("command")
            .and_then(|command| command.as_array())
            .map(|items| {
                items
                    .iter()
                    .filter_map(|item| item.as_str().map(str::to_string))
                    .collect()
            })
            .expect("command"),
        cwd: PathBuf::from(value.get("cwd").and_then(|cwd| cwd.as_str()).expect("cwd")),
        expect_exit_code: 0,
        expect_file: None,
        expect_digest: None,
        artifacts: Vec::new(),
    }
}

/// A spec whose program does not exist on any machine: the verifier cannot even
/// spawn it, so no judgement about the work exists.
fn missing_program(workspace: &Path) -> Value {
    json!({
        "command": ["pet-harness-verifier-that-does-not-exist-xyz"],
        "cwd": display(workspace),
        "expectExitCode": 0,
    })
}

/// A check that outlives the verifier's own deadline. `ping` is the portable-enough
/// sleeper this workspace already uses for deadline tests.
fn sleeper(argv_seconds: u32) -> Vec<String> {
    if cfg!(windows) {
        vec![
            "ping".to_string(),
            "-n".to_string(),
            (argv_seconds + 1).to_string(),
            "127.0.0.1".to_string(),
        ]
    } else {
        vec!["sleep".to_string(), argv_seconds.to_string()]
    }
}

fn reason_code(terminal: &Value) -> String {
    terminal["reasonCodes"]
        .as_array()
        .and_then(|codes| codes.first())
        .and_then(|code| code["code"].as_str())
        .unwrap_or_default()
        .to_string()
}

fn reason_detail_of(terminal: &Value) -> String {
    terminal["reasonCodes"]
        .as_array()
        .and_then(|codes| codes.first())
        .and_then(|code| code["detail"].as_str())
        .unwrap_or_default()
        .to_string()
}

// ---------------------------------------------------------------------------
// 1. No criterion at all
// ---------------------------------------------------------------------------

/// An open task — "write the report" — with no `verification`. The model does the
/// work and answers; nothing in this turn can judge that answer.
///
/// The honest terminal is `delivered_unverified·delivered_without_criteria`: the answer
/// was delivered, and no criterion was ever declared to judge it (W30-N07). It must not be
/// `failed` — a turn nothing judged has not failed — and it must not be
/// `verification_failed` (a check ran and rejected the work) or
/// `verification_inconclusive` (a declared check could not judge it). Partiality is still
/// `partial: true` + `pendingItems`, and no verdict exists, so nothing may name one.
#[tokio::test(flavor = "multi_thread")]
async fn an_open_task_without_a_criterion_is_delivered_unverified() {
    let layout = Layout::new("no-spec");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "the report body")]),
        ScriptedTurn::text("报告写好了，放在 workspace/report.txt。"),
    ]);
    let fixture = Fixture::new(layout, script);
    let report = fixture
        .runner()
        .run_turn(
            fixture.request("写一份报告，越细越好", None),
            fixture.control(),
        )
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(
        report.reason_codes.len(),
        1,
        "the fifth state carries exactly one code: {:?}",
        report.reason_codes
    );
    assert_eq!(
        report.reason_codes[0].code, "delivered_without_criteria",
        "nothing judged this turn, and the code says so: {:?}",
        report.reason_codes
    );
    assert_eq!(
        report.exit_code, 5,
        "delivered-but-unverified is its own exit code, not a failure"
    );
    let detail = report.reason_codes[0].detail.clone().unwrap_or_default();
    assert!(
        detail.contains("no verification spec"),
        "the terminal names the missing criterion: {detail}"
    );
    assert!(
        detail.chars().count() <= 1024,
        "the detail stays inside its cap: {detail}"
    );
    // No verdict exists, so the report must not name one.
    assert_eq!(report.verification_id, None);
    assert_eq!(report.verification_verdict, None);
    assert_eq!(fixture.verifier.runs(), 0, "no check was declared");
    assert_eq!(report.model_calls, 2, "{report:?}");

    // The answer is delivered, not dropped: the user gets it with a pending item that
    // names what was never set up to judge it.
    let terminal = fixture.of_category(Category::TurnTerminal).last().cloned();
    let terminal = terminal.expect("one turn_terminal").payload.clone();
    assert_eq!(reason_code(&terminal), "delivered_without_criteria");
    assert!(
        terminal["verificationId"].is_null(),
        "the fifth state names no verification, explicitly: {terminal}"
    );
    assert!(
        !terminal["partialResultsRef"].is_null(),
        "the turn committed work, so partial results survive: {terminal}"
    );
    let pending = terminal["pendingItems"]
        .as_array()
        .expect("pendingItems array");
    assert!(
        pending
            .iter()
            .any(|item| item.as_str().unwrap_or_default().contains("verification")),
        "the terminal names the missing criterion: {terminal}"
    );

    let delivery = fixture.delivery();
    assert_eq!(delivery["partial"], true, "{delivery}");
    assert!(delivery["verificationId"].is_null(), "{delivery}");
    let delivery_pending = delivery["pendingItems"]
        .as_array()
        .expect("delivery pendingItems");
    assert!(
        !delivery_pending.is_empty(),
        "a partial delivery always names what is open: {delivery}"
    );
    let content_ref = delivery["contentRef"]["digest"]
        .as_str()
        .expect("content digest");
    assert!(
        fixture.blob_text(content_ref).contains("report.txt"),
        "the delivered answer is the one the model actually gave"
    );

    // Nothing can be fixed by the model: no follow-up request, no second answer.
    assert_eq!(
        fixture.user_intents(),
        1,
        "no verdict exists, so there is no finding to hand back"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 2. The criterion exists but cannot run
// ---------------------------------------------------------------------------

/// A declared check whose program does not exist. This is the shape a real user hits
/// after renaming a tool or moving a venv: the criterion is well-formed, the machine
/// cannot run it.
///
/// Same terminal class as case 1 (`verification_inconclusive`), and the details must
/// tell the two apart — "you declared no criterion" and "your criterion could not be
/// started" are different facts with different fixes.
#[tokio::test(flavor = "multi_thread")]
async fn a_criterion_that_cannot_start_is_inconclusive_and_names_its_own_cause() {
    let layout = Layout::new("missing-program");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "the report body")]),
        ScriptedTurn::text("报告写好了。"),
    ]);
    let fixture = Fixture::new(layout, script);
    let spec = missing_program(&fixture.layout.workspace);
    let report = fixture
        .runner()
        .run_turn(fixture.request("写一份报告", Some(spec)), fixture.control())
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(
        report.reason_codes[0].code, "verification_inconclusive",
        "{:?}",
        report.reason_codes
    );
    let detail = report.reason_codes[0].detail.clone().unwrap_or_default();
    assert!(
        detail.contains("environment_not_reproducible"),
        "the record keeps the verifier's own reason code: {detail}"
    );
    assert!(
        !detail.contains("no verification spec"),
        "this is not the missing-spec case: {detail}"
    );
    assert_eq!(fixture.verifier.runs(), 1, "the check was attempted once");
    assert_eq!(
        report.verification_verdict,
        Some(pet_kernel::Verdict::Inconclusive),
        "the verifier reported exactly that it could not judge"
    );
    assert!(
        report.verification_id.is_some(),
        "a reader can still open the inconclusive evidence"
    );
    assert_eq!(
        fixture.user_intents(),
        1,
        "no follow-up for an unrunnable check"
    );

    let delivery = fixture.delivery();
    assert_eq!(delivery["partial"], true, "{delivery}");
    assert!(
        !delivery["pendingItems"]
            .as_array()
            .expect("pendingItems")
            .is_empty(),
        "{delivery}"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 3. The verifier itself overruns
// ---------------------------------------------------------------------------

/// The check never finishes: the verifier stops it at its own deadline. A stopped run
/// judged nothing, so the turn must say `verification_inconclusive` and name
/// `verifier_timeout` — not hand the model a "finding" it cannot act on, and not tell
/// the user their work was rejected.
#[tokio::test(flavor = "multi_thread")]
async fn a_verifier_that_overruns_its_own_deadline_judges_nothing() {
    let layout = Layout::new("deadline");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "the report body")]),
        ScriptedTurn::text("报告写好了。"),
    ]);
    let fixture = Fixture::with_verifier(layout, script, RecordingVerifier::with_timeout_ms(400));
    let spec = json!({
        "command": sleeper(5),
        "cwd": display(&fixture.layout.workspace),
        "expectExitCode": 0,
    });
    let started = Instant::now();
    let report = fixture
        .runner()
        .run_turn(fixture.request("写一份报告", Some(spec)), fixture.control())
        .await
        .expect("the turn ends");
    assert!(
        started.elapsed() < Duration::from_secs(30),
        "the verifier's deadline bounds the turn"
    );

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(
        report.reason_codes[0].code, "verification_inconclusive",
        "{:?}",
        report.reason_codes
    );
    let detail = report.reason_codes[0].detail.clone().unwrap_or_default();
    assert!(
        detail.contains("verifier_timeout"),
        "the record says the verifier ran out of time: {detail}"
    );
    assert_eq!(fixture.verifier.runs(), 1, "one attempt, no retry");
    assert_eq!(fixture.user_intents(), 1, "a timeout is not a finding");
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 3b. The verifier is not reachable at all
// ---------------------------------------------------------------------------

/// A verifier that fails before producing any record — a port that returns an error
/// rather than an outcome (a missing store, a harness that cannot even build the
/// context). No verdict exists, so this must land in the same honest terminal rather
/// than in `verification_failed`.
struct UnreachableVerifier;

impl Verifier for UnreachableVerifier {
    fn verify<'a>(
        &'a self,
        _ctx: VerifyContext,
    ) -> BoxFut<'a, Result<VerificationOutcome, String>> {
        Box::pin(async move { Err("the verification port is unavailable".to_string()) })
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_verifier_that_cannot_be_reached_at_all_judges_nothing() {
    let layout = Layout::new("unreachable");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "the report body")]),
        ScriptedTurn::text("报告写好了。"),
    ]);
    let fixture = Fixture::new(layout, script);
    let spec = json!({
        "command": ["cmd", "/c", "exit 0"],
        "cwd": display(&fixture.layout.workspace),
        "expectExitCode": 0,
    });
    let report = fixture
        .runner_with(Arc::new(UnreachableVerifier))
        .run_turn(fixture.request("写一份报告", Some(spec)), fixture.control())
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(
        report.reason_codes[0].code, "verification_inconclusive",
        "{:?}",
        report.reason_codes
    );
    let detail = report.reason_codes[0].detail.clone().unwrap_or_default();
    assert!(
        detail.contains("the verifier could not run"),
        "the terminal says the verifier never ran: {detail}"
    );
    assert_eq!(report.verification_verdict, None, "no verdict exists");
    assert_eq!(
        fixture.user_intents(),
        1,
        "nothing to hand back to the model"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 4. The control: a check that really judged the work
// ---------------------------------------------------------------------------

/// A check that ran, exited non-zero and said why. This is "the work did not meet the
/// criterion", and it keeps exactly the code it always had. The point of the test is
/// that the two are *different codes*: one terminal class cannot be reworded into the
/// other by the product layer.
#[tokio::test(flavor = "multi_thread")]
async fn a_check_that_judged_the_work_stays_a_verification_failure() {
    let layout = Layout::new("judged");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "an unfinished draft")]),
        ScriptedTurn::text("写完了。"),
        ScriptedTurn::text("又写了一遍，还是没改。"),
        ScriptedTurn::text("第三次。"),
        ScriptedTurn::text("第四次。"),
    ]);
    let fixture = Fixture::new(layout, script);
    // Exits 1 because the file does not hold the expected content: a judgement.
    let spec = json!({
        "command": if cfg!(windows) {
            json!(["cmd", "/c", "exit 1"])
        } else {
            json!(["sh", "-c", "exit 1"])
        },
        "cwd": display(&fixture.layout.workspace),
        "expectExitCode": 0,
    });
    let report = fixture
        .runner()
        .run_turn(fixture.request("写一份报告", Some(spec)), fixture.control())
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(
        report.reason_codes[0].code, "verification_failed",
        "a rejected answer is not an unjudged one: {:?}",
        report.reason_codes
    );
    assert_eq!(
        report.verification_verdict,
        Some(pet_kernel::Verdict::Failed)
    );
    assert!(
        report.reason_codes[0]
            .detail
            .clone()
            .unwrap_or_default()
            .contains("independent verifier"),
        "the failure detail still quotes the verifier: {:?}",
        report.reason_codes
    );
    // The existing follow-up machinery is untouched: a rejected answer is handed
    // back to the model, which is the whole point of `verification_failed`.
    assert!(
        fixture.user_intents() > 1,
        "a failing check is still a finding the model can act on"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 5. The verified success path is byte-for-byte what it was
// ---------------------------------------------------------------------------

/// A check that passes on the first answer still completes, still carries
/// `completed_verified`, still names its verification, and still delivers a
/// non-partial answer with no pending items. Nothing about A8 may reach this path.
#[tokio::test(flavor = "multi_thread")]
async fn a_check_that_passes_still_completes_exactly_as_before() {
    let layout = Layout::new("verified");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "the final version")]),
        ScriptedTurn::text("报告写好了，已核对。"),
    ]);
    let fixture = Fixture::new(layout, script);
    let spec = json!({
        "command": if cfg!(windows) {
            json!(["cmd", "/c", "exit 0"])
        } else {
            json!(["sh", "-c", "exit 0"])
        },
        "cwd": display(&fixture.layout.workspace),
        "expectExitCode": 0,
    });
    let report = fixture
        .runner()
        .run_turn(fixture.request("写一份报告", Some(spec)), fixture.control())
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::Completed);
    assert_eq!(report.reason_codes[0].code, "completed_verified");
    assert_eq!(
        report.verification_verdict,
        Some(pet_kernel::Verdict::Verified)
    );
    assert!(report.verification_id.is_some());
    assert_eq!(report.model_calls, 2, "one check, one answer, no follow-up");
    assert_eq!(fixture.user_intents(), 1);
    assert_eq!(fixture.verifier.runs(), 1);

    let terminal = fixture.of_category(Category::TurnTerminal);
    let terminal = terminal.last().expect("terminal").payload.clone();
    assert_eq!(terminal["terminalState"], "completed");
    assert_eq!(reason_code(&terminal), "completed_verified");
    assert!(
        terminal.get("pendingItems").is_none()
            || terminal["pendingItems"]
                .as_array()
                .expect("pendingItems")
                .is_empty(),
        "{terminal}"
    );
    let delivery = fixture.delivery();
    assert_eq!(delivery["partial"], false, "{delivery}");
    assert!(
        delivery["verificationId"].is_string(),
        "a non-partial delivery is covered by its verdict: {delivery}"
    );
    assert_eq!(
        delivery["pendingItems"]
            .as_array()
            .map(Vec::len)
            .unwrap_or_default(),
        0,
        "{delivery}"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 5b. The code cannot be used to claim success, and cannot be used without a reason
// ---------------------------------------------------------------------------

/// Two structural facts about the new code, checked against the real write-time gate.
///
/// The point is that "add a reason code" must not open a hole. A registered code is by
/// definition admissible, so what has to hold is: it lives in the **failed** set (never in
/// the completed set, which is what every UI reads as success), and it is still subject to
/// the rule that every failed reason carries a detail — the parameter is where the
/// missing judgement gets named, and a code without one would be an unreadable failure.
#[test]
fn the_inconclusive_code_belongs_to_the_failed_set_and_still_needs_a_detail() {
    assert!(pet_kernel::event::REASON_CODES_FAILED.contains(&"verification_inconclusive"));
    assert!(!pet_kernel::event::REASON_CODES_COMPLETED.contains(&"verification_inconclusive"));
    assert!(!pet_kernel::event::REASON_CODES_CANCELLED.contains(&"verification_inconclusive"));
    assert!(!pet_kernel::event::REASON_CODES_BUDGET.contains(&"verification_inconclusive"));
    assert!(pet_kernel::event::is_reason_code(
        "verification_inconclusive"
    ));

    let envelope = |reason: serde_json::Value| {
        let now = pet_kernel::time::now_rfc3339_millis();
        pet_kernel::event::EventEnvelope {
            event_id: "event:e1".to_string(),
            schema_version: pet_kernel::event::EVENTS_SCHEMA_VERSION.to_string(),
            category: pet_kernel::event::Category::TurnTerminal,
            identity: Identity::new(
                "profile:test",
                "instance:a8",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
            sequence: 1,
            watermark: pet_kernel::event::Watermark::durable(
                &now,
                "tx-1",
                pet_kernel::event::FsyncScope::ProcessKill,
            ),
            recorded_at: now,
            payload: json!({
                "turnId": "turn:t1",
                "terminalState": "failed",
                "reasonCodes": [reason],
                "verificationId": null,
                "partialResultsRef": null,
                "budgetSnapshotRef": null,
                "pendingItems": ["no criterion"],
                "finalizationAttempts": 0,
                "quiescence": {
                    "cancelRequested": false,
                    "logicalResultSettled": true,
                    "executionQuiescent": true,
                    "sideEffectUnknown": false,
                },
            }),
        }
    };

    let with_detail = envelope(json!({
        "code": "verification_inconclusive",
        "detail": "no verification spec was supplied",
    }));
    assert_eq!(
        pet_kernel::event::validate_event(&with_detail),
        Ok(()),
        "a detail-carrying inconclusive terminal is admissible"
    );

    let without_detail = envelope(json!({"code": "verification_inconclusive"}));
    let error = pet_kernel::event::validate_event(&without_detail)
        .expect_err("a failed reason without a detail is rejected (L3)");
    assert!(error.contains("detail"), "{error}");
}

// ---------------------------------------------------------------------------
// 6. The same terminal over a real process
// ---------------------------------------------------------------------------

fn binary() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"))
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-inconclusive-proc-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn profile_for(root: &Path) -> String {
    let name = root
        .file_name()
        .map(|name| name.to_string_lossy().to_string())
        .unwrap_or_else(|| "default".to_string());
    format!("profile:{}", name.replace(['-', '.'], "_"))
}

/// A real `pet-harness serve --stdio` process, a real store, a real verifier child
/// that cannot be spawned. This is the E2 sample for A8: the terminal the user's
/// product path receives is produced by the process, not by a fixture.
#[test]
fn the_inconclusive_terminal_reaches_a_real_process() {
    let root = temp_root("missing-program");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({
                "path": display(&root.join("workspace").join("report.txt")),
                "content": "the report body",
            }),
            delay_ms: None,
        }]),
        ScriptedTurn::text("报告写好了。"),
    ]);
    let script_path = root.join("script.json");
    std::fs::write(&script_path, script.to_json()).expect("script");
    let profile = profile_for(&root);

    let mut child = Command::new(binary())
        .arg("serve")
        .arg("--root")
        .arg(root.join("store"))
        .arg("--workspace")
        .arg(root.join("workspace"))
        .arg("--profile")
        .arg(&profile)
        .arg("--script")
        .arg(&script_path)
        .arg("--stdio")
        .arg("--approval")
        .arg("allow")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::from(
            std::fs::File::create(root.join("server.err")).expect("stderr file"),
        ))
        .spawn()
        .expect("spawn pet-harness serve --stdio");
    let mut stdin = child.stdin.take().expect("stdin");
    let mut reader = BufReader::new(child.stdout.take().expect("stdout"));

    let send = |stdin: &mut std::process::ChildStdin, frame: Value| {
        let mut text = serde_json::to_vec(&frame).expect("frame");
        text.push(b'\n');
        stdin.write_all(&text).expect("write");
        stdin.flush().expect("flush");
    };
    let read_until = |reader: &mut BufReader<std::process::ChildStdout>, id: u64| -> Value {
        let deadline = Instant::now() + Duration::from_secs(60);
        loop {
            let mut line = String::new();
            if reader.read_line(&mut line).unwrap_or(0) == 0 {
                panic!("stdio server closed before answering id {id}");
            }
            if Instant::now() > deadline {
                panic!("timed out waiting for id {id}");
            }
            let Ok(value) = serde_json::from_str::<Value>(line.trim()) else {
                continue;
            };
            if value.get("id") == Some(&json!(id)) {
                return value;
            }
        }
    };

    send(
        &mut stdin,
        json!({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "hello",
            "params": {
                "protocolVersion": "ipc/1",
                "minProtocolVersion": "ipc/1",
                "clientKind": "test",
                "clientVersion": "1",
                "features": [{"name": "durable-stream", "required": true}],
                "transport": "windows-named-pipe",
            },
        }),
    );
    let hello = read_until(&mut reader, 1);
    assert_eq!(hello["result"]["kind"], "hello", "{hello}");
    let epoch = hello["result"]["instanceEpoch"].as_u64().expect("epoch");
    let instance = hello["result"]["instanceId"]
        .as_str()
        .expect("instance")
        .to_string();
    let identity = json!({
        "profileId": profile,
        "instanceId": instance,
        "instanceEpoch": epoch,
        "backendId": "backend:local-harness",
        "sessionId": "session:a8",
        "branchId": "branch:main",
    });
    send(
        &mut stdin,
        json!({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session.attach",
            "params": {
                "identity": identity,
                "cursor": {"mode": "live_only", "instanceId": instance,
                           "instanceEpoch": epoch, "sequence": 0},
                "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
            },
        }),
    );
    let attach = read_until(&mut reader, 2);
    assert_eq!(attach["result"]["kind"], "attach", "{attach}");

    let payload = json!({
        "text": "写一份报告",
        "verification": {
            "command": ["pet-harness-verifier-that-does-not-exist-xyz"],
            "cwd": display(&root.join("workspace")),
            "expectExitCode": 0,
        },
    });
    send(
        &mut stdin,
        json!({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "session.submit",
            "params": {
                "identity": identity,
                "submission": {"submissionId": "submission:a8-1", "payload": payload},
            },
        }),
    );
    let submit = read_until(&mut reader, 3);
    assert_eq!(
        submit["result"]["receipt"]["status"], "accepted",
        "{submit}"
    );

    let deadline = Instant::now() + Duration::from_secs(90);
    let mut terminal: Option<Value> = None;
    let mut delivery: Option<Value> = None;
    while Instant::now() < deadline {
        let mut line = String::new();
        if reader.read_line(&mut line).unwrap_or(0) == 0 {
            break;
        }
        let Ok(value) = serde_json::from_str::<Value>(line.trim()) else {
            continue;
        };
        if value["method"] != "event" || value["params"]["class"] != "durable" {
            continue;
        }
        let category = value["params"]["envelope"]["category"]
            .as_str()
            .unwrap_or_default();
        if category == "delivery" {
            delivery = Some(value["params"]["envelope"]["payload"].clone());
        }
        if category == "turn_terminal" {
            terminal = Some(value["params"]["envelope"]["payload"].clone());
            break;
        }
    }
    let terminal = match terminal {
        Some(terminal) => terminal,
        None => {
            let stderr = std::fs::read_to_string(root.join("server.err")).unwrap_or_default();
            panic!("no turn_terminal over stdio. server stderr:\n{stderr}");
        }
    };
    assert_eq!(terminal["terminalState"], "failed", "{terminal}");
    assert_eq!(
        reason_code(&terminal),
        "verification_inconclusive",
        "the product path must receive the inconclusive terminal, not a false failure: \
         {terminal}"
    );
    assert!(
        reason_detail_of(&terminal).contains("environment_not_reproducible"),
        "{terminal}"
    );
    let delivery = delivery.expect("a delivery record even without a verdict");
    assert_eq!(delivery["partial"], true, "{delivery}");
    assert!(
        !delivery["pendingItems"]
            .as_array()
            .expect("pendingItems")
            .is_empty(),
        "{delivery}"
    );

    send(
        &mut stdin,
        json!({"jsonrpc": "2.0", "id": 4, "method": "server.shutdown", "params": {"owner": true}}),
    );
    let shutdown = read_until(&mut reader, 4);
    assert_eq!(shutdown["result"]["kind"], "shutdown", "{shutdown}");
    let status = child.wait().map(|status| status.code()).unwrap_or(None);
    assert!(status.is_some(), "the server must exit after shutdown");
    let _ = std::fs::remove_dir_all(&root);
}
