//! A stop checkpoint that cannot decide must not turn a delivered answer into a failed
//! verification.
//!
//! `--turn-checkpoints` is what the product launches (the panel enables it through
//! `budget_args`), so every ordinary turn asks a second question after the model proposes to
//! stop: "is the goal done?" That question expects `{"status": ...}` and nothing else. A
//! model that answers it with prose — or answers `{"status":"blocked"}` — leaves the gate
//! without an actionable decision.
//!
//! Before this file, that ending was reported as `failed · verification_inconclusive`. The
//! work had not been judged by anything: no `VerifySpec` was declared and no verifier ran, so
//! the reason code named a verification that did not exist, and the answer that had already
//! been delivered was labelled a failure. `contracts/turn-lifecycle.md` §2 (W30-N07) moved
//! exactly this case out of `verification_inconclusive` — "no criterion declared, answer
//! delivered" is `delivered_unverified` — and the checkpoint door re-created it.
//!
//! What is pinned here:
//!
//! - prose from the checkpoint and an explicit `blocked` decision both end
//!   `delivered_unverified · delivered_without_criteria`, with the answer in a delivery blob
//!   and the gate's own reason in `pendingItems`;
//! - the fifth state still does not swallow a turn whose criterion was judged: with a
//!   `VerifySpec` the verifier runs and a pass still ends `completed`.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Arc;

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
use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
use pet_store::{Store, StoreOptions};

struct Layout {
    root: PathBuf,
    workspace: PathBuf,
}

impl Layout {
    fn new(label: &str) -> Layout {
        let root = std::env::temp_dir().join(format!(
            "pet-checkpoint-blocked-{label}-{}-{}",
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

struct CountingVerifier {
    inner: ProcessVerifier,
    runs: AtomicU64,
}

impl CountingVerifier {
    fn new() -> CountingVerifier {
        CountingVerifier {
            inner: ProcessVerifier::new(),
            runs: AtomicU64::new(0),
        }
    }

    fn runs(&self) -> u64 {
        self.runs.load(Ordering::SeqCst)
    }
}

impl Verifier for CountingVerifier {
    fn verify<'a>(&'a self, ctx: VerifyContext) -> BoxFut<'a, Result<VerificationOutcome, String>> {
        self.runs.fetch_add(1, Ordering::SeqCst);
        self.inner.verify(ctx)
    }
}

struct Fixture {
    layout: Layout,
    store: Store,
    provider: Arc<ScriptedProvider>,
    verifier: Arc<CountingVerifier>,
    identity: Identity,
}

impl Fixture {
    /// The checkpoint answer is the second scripted turn: the loop asks for one answer, then
    /// one stop decision, and nothing else.
    fn new(label: &str, answer: &str, checkpoint: &str) -> Fixture {
        let layout = Layout::new(label);
        let store = Store::open(StoreOptions::new(
            layout.root.join("store"),
            "profile:test",
            "instance:checkpoint",
            1,
        ))
        .expect("store opens");
        let script = Script::new(vec![
            ScriptedTurn::text(answer),
            ScriptedTurn::text(checkpoint),
        ]);
        Fixture {
            provider: Arc::new(ScriptedProvider::new(script)),
            verifier: Arc::new(CountingVerifier::new()),
            identity: Identity::new(
                "profile:test",
                "instance:checkpoint",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
            layout,
            store,
        }
    }

    fn runner(&self) -> TurnRunner {
        self.runner_with(self.verifier.clone())
    }

    fn runner_with(&self, verifier: Arc<dyn Verifier>) -> TurnRunner {
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            pet_tools::registry(&self.layout.workspace),
            PolicyConfig::for_workspace(&display(&self.layout.workspace), 1)
                .journal_root(&display(&self.layout.root.join("store"))),
            verifier,
            LoopConfig {
                provider_id: self.provider.script().provider_id.clone(),
                model_id: self.provider.script().model_id.clone(),
                mode: PermissionMode::Interactive,
                interactive: true,
                ui_available: true,
                turn_checkpoints: true,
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
            verification: verification.map(|value| spec(&value)),
            attachments: Vec::new(),
        }
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
    }
}

fn spec(value: &Value) -> VerifySpec {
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

const ANSWER: &str = "已收到背景说明，本轮不调用任何工具。";

fn pending_items(fixture: &Fixture) -> Vec<String> {
    let terminal = fixture
        .events()
        .into_iter()
        .rfind(|event| event.category == Category::TurnTerminal)
        .expect("one turn_terminal");
    terminal.payload["pendingItems"]
        .as_array()
        .expect("pendingItems array")
        .iter()
        .map(|item| item.as_str().unwrap_or_default().to_string())
        .collect()
}

fn cleanup(fixture: Fixture) {
    let root = fixture.layout.root.clone();
    drop(fixture);
    let _ = std::fs::remove_dir_all(root);
}

// ---------------------------------------------------------------------------
// 1. The gate could not decide, and no criterion was declared
// ---------------------------------------------------------------------------

/// A checkpoint answering in prose. The model was told to reply with JSON and did not; the
/// gate therefore has no decision. The answer is still the answer the user asked for, and
/// nothing judged it, so the honest terminal is the fifth state.
#[tokio::test(flavor = "multi_thread")]
async fn a_prose_checkpoint_delivers_the_answer_as_unverified() {
    let fixture = Fixture::new("prose", ANSWER, "已确认：目标已经达成。");
    let report = fixture
        .runner()
        .run_turn(fixture.request("说明一下背景", None), fixture.control())
        .await
        .expect("the turn ends");

    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "an answer nobody judged is delivered, not failed: {report:?}"
    );
    assert_eq!(report.reason_codes.len(), 1, "{report:?}");
    assert_eq!(
        report.reason_codes[0].code, "delivered_without_criteria",
        "no criterion was declared, so no verification code may be written: {:?}",
        report.reason_codes
    );
    assert_eq!(
        report.exit_code, 5,
        "delivered-but-unverified has its own exit code"
    );
    assert_eq!(
        report.verification_id, None,
        "no verification exists to name"
    );
    assert_eq!(
        report.verification_verdict, None,
        "no verdict exists to report"
    );
    assert_eq!(
        fixture.verifier.runs(),
        0,
        "nothing was declared, so nothing ran"
    );
    assert_eq!(
        report.model_calls, 2,
        "one answer, one checkpoint: {report:?}"
    );

    let pending = pending_items(&fixture);
    assert!(
        pending
            .iter()
            .any(|item| item.contains("stop checkpoint could not decide")),
        "the durable record still says the gate did not clear: {pending:?}"
    );
    cleanup(fixture);
}

/// A checkpoint that explicitly answers `blocked`. Same terminal: the gate said it could not
/// finish the goal, and that is a pending item, not a verdict on an answer nobody examined.
#[tokio::test(flavor = "multi_thread")]
async fn an_explicit_blocked_checkpoint_also_delivers_unverified() {
    let fixture = Fixture::new(
        "blocked",
        ANSWER,
        "{\"status\":\"blocked\",\"reason\":\"需要用户补充目标\"}",
    );
    let report = fixture
        .runner()
        .run_turn(fixture.request("说明一下背景", None), fixture.control())
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(
        report.reason_codes[0].code, "delivered_without_criteria",
        "{:?}",
        report.reason_codes
    );
    let pending = pending_items(&fixture);
    assert!(
        pending.iter().any(|item| item.contains("需要用户补充目标")),
        "the gate's own reason survives into the record: {pending:?}"
    );
    cleanup(fixture);
}

// ---------------------------------------------------------------------------
// 2. The fifth state must not swallow a judged turn
// ---------------------------------------------------------------------------

/// The same blocked checkpoint, but this submission declared a criterion. The verifier runs
/// and passes, so the turn is `completed` — the fall-through above may not turn a judged
/// turn into "nobody looked".
#[tokio::test(flavor = "multi_thread")]
async fn a_blocked_checkpoint_still_lets_the_verifier_complete_the_turn() {
    let fixture = Fixture::new("judged", ANSWER, "已确认：目标已经达成。");
    let verification = json!({
        "command": if cfg!(windows) { json!(["cmd", "/c", "exit 0"]) }
                   else { json!(["sh", "-c", "exit 0"]) },
        "cwd": display(&fixture.layout.workspace),
    });
    let report = fixture
        .runner()
        .run_turn(
            fixture.request("说明一下背景", Some(verification)),
            fixture.control(),
        )
        .await
        .expect("the turn ends");

    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "a declared criterion that passed still completes the turn: {report:?}"
    );
    assert_eq!(
        report.reason_codes[0].code, "completed_verified",
        "{report:?}"
    );
    assert_eq!(fixture.verifier.runs(), 1, "the criterion was actually run");
    cleanup(fixture);
}

fn command_verification(fixture: &Fixture) -> Value {
    json!({
        "command": if cfg!(windows) { json!(["cmd", "/c", "exit 0"]) }
                   else { json!(["sh", "-c", "exit 0"]) },
        "cwd": display(&fixture.layout.workspace),
    })
}

#[derive(Default)]
struct HeldVerifier {
    entered: tokio::sync::Notify,
    release: tokio::sync::Notify,
}

impl Verifier for HeldVerifier {
    fn verify<'a>(&'a self, ctx: VerifyContext) -> BoxFut<'a, Result<VerificationOutcome, String>> {
        Box::pin(async move {
            let result = ProcessVerifier::new().verify(ctx).await;
            self.entered.notify_one();
            self.release.notified().await;
            result
        })
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn stop_before_verifier_returns_keeps_evidence_and_prevents_delivery() {
    let fixture = Fixture::new("stop-verifier", ANSWER, "checkpoint prose");
    let verifier = Arc::new(HeldVerifier::default());
    let runner = fixture.runner_with(verifier.clone());
    let control = fixture.control();
    let cancel = control.cancel.clone();
    let stop = async {
        verifier.entered.notified().await;
        assert!(cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis()));
        verifier.release.notify_one();
    };
    let request = fixture.request("说明一下背景", Some(command_verification(&fixture)));
    let (report, ()) = tokio::time::timeout(std::time::Duration::from_secs(20), async {
        tokio::join!(runner.run_turn(request, control), stop)
    })
    .await
    .expect("verifier reaches the barrier");
    let report = report.expect("turn settles");
    assert_eq!(report.terminal_state, TerminalState::Cancelled);
    assert_eq!(report.model_calls, 2);
    let events = fixture.events();
    assert!(events.iter().any(|event| {
        event.category == Category::VerificationEvidence && event.payload["verdict"] == "verified"
    }));
    assert!(!events
        .iter()
        .any(|event| event.category == Category::Delivery));
    assert_eq!(
        events
            .iter()
            .filter(|event| event.category == Category::TurnTerminal)
            .count(),
        1
    );
    cleanup(fixture);
}

struct InspectDeliveryPublish {
    store: Store,
    saw_delivery: std::sync::atomic::AtomicBool,
    terminal_already_published: std::sync::atomic::AtomicBool,
}

impl pet_loop::DisplaySink for InspectDeliveryPublish {
    fn display(&self, _: pet_loop::DisplayUpdate<'_>) {}

    fn diagnostic(&self, _: &Identity, _: &str, _: &str) {}

    fn durable(&self, event: &EventEnvelope) {
        if event.category == Category::Delivery {
            self.saw_delivery.store(true, Ordering::SeqCst);
            let high = self
                .store
                .high_watermark("session:s1", "branch:b1")
                .expect("watermark");
            let events = self
                .store
                .read_all_events("session:s1", "branch:b1")
                .expect("events");
            self.terminal_already_published.store(
                events.iter().any(|event| {
                    event.category == Category::TurnTerminal && event.sequence <= high
                }),
                Ordering::SeqCst,
            );
        }
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn delivery_publication_already_exposes_its_terminal() {
    for verified in [false, true] {
        let fixture = Fixture::new(&format!("publish-{verified}"), ANSWER, "checkpoint prose");
        let display = Arc::new(InspectDeliveryPublish {
            store: fixture.store.clone(),
            saw_delivery: false.into(),
            terminal_already_published: false.into(),
        });
        let mut control = fixture.control();
        control.display = display.clone();
        let verification = verified.then(|| command_verification(&fixture));
        let report = fixture
            .runner()
            .run_turn(fixture.request("说明一下背景", verification), control)
            .await
            .expect("turn settles");
        assert!(display.saw_delivery.load(Ordering::SeqCst));
        assert!(display.terminal_already_published.load(Ordering::SeqCst));
        assert_eq!(
            report.terminal_state,
            if verified {
                TerminalState::Completed
            } else {
                TerminalState::DeliveredUnverified
            }
        );
        drop(display);
        cleanup(fixture);
    }
}
