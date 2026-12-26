//! W31 / N07: the fifth terminal has to be *reachable*, and only by the turn that earns it.
//!
//! W30 fixed what the fifth state may say; nothing produced it. This file pins the
//! production branch: a submission that declares **no** criterion, whose answer really
//! reached the durable delivery blob, whose turn was not cancelled, not budget-stopped and
//! left nothing unresolved, now ends `delivered_unverified · delivered_without_criteria`
//! with exit code 5 — and every turn that is *not* that one keeps the terminal it had.
//!
//! Two halves, and both matter:
//!
//! * the accepted half — the ordinary question-and-answer turn (`spec = null`,
//!   `model_message = 1`, `verification_evidence = 0`, exit 5), measured on the persisted
//!   turn row, the terminal payload and the delivery blob, not on the in-process report
//!   alone;
//! * the refused half — explicit `artifacts` with nothing written, an explicit command that
//!   fails, an empty answer, a cancel that lands in the window between the answer and the
//!   close, a tool that still owes something at turn end, and a declared criterion whose
//!   verifier cannot judge. None of them may borrow the neutral state (W30-N07 §2, §7-2).
//!
//! What the last group protects is the one risk the ruling called highest: "no criterion was
//! declared" must never absorb "a criterion was declared and could not be used", because
//! that would dress a real defect as a neutral delivery while every positive test still
//! passed.

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};
use tokio::sync::Notify;

use pet_kernel::event::{Category, EffectClass, ErrorClass, Outcome, RiskLevel, TerminalState};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, PermissionMode, PreparedCall, RecheckOutcome, Tool, ToolCallDraft,
    ToolContext, ToolDescriptor, ToolError, ToolExecution, ToolRegistry, VerifyMode,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity, IntentKind, VerifySpec};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

const SESSION: &str = "session:w31";
const BRANCH: &str = "branch:b1";
const TURN: &str = "turn:t1";

// ---------------------------------------------------------------------------
// The turn that is only an answer
// ---------------------------------------------------------------------------

/// A tool that answers the two questions the loop asks *around* the delivery, and never
/// runs anything itself.
///
/// `before_delivery` is the only point between "the model answered" and "the turn closes",
/// so a cancel that lands in that window really lands there — that window is what the
/// ruling's "已取消不得冒领新态" has to cover, and no scripted provider can produce it.
/// `on_turn_end` is where a tool states what it still owes, which is the fact behind
/// "无未决副作用".
struct TurnEdge {
    cancel_on_delivery: Option<CancelToken>,
    turn_end_barrier: Option<(Arc<Notify>, Arc<Notify>)>,
    owed: Vec<String>,
}

impl Tool for TurnEdge {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "test.turnedge".to_string(),
            implementation_version: "1".to_string(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: 1_000,
            max_output_bytes: 1_024,
            approval_requirement: ApprovalRequirement::None,
            description: "a tool that exists only to answer questions about the turn's edges"
                .to_string(),
            parameters: json!({"type": "object", "properties": {}}),
        }
    }

    fn before_delivery<'a>(
        &'a self,
        _identity: &'a Identity,
    ) -> BoxFut<'a, Result<Option<ToolCallDraft>, String>> {
        Box::pin(async move {
            if let Some(token) = &self.cancel_on_delivery {
                token.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
            }
            Ok(None)
        })
    }

    fn on_turn_end<'a>(&'a self, _identity: &'a Identity) -> BoxFut<'a, Vec<String>> {
        Box::pin(async move {
            if let Some((entered, release)) = &self.turn_end_barrier {
                entered.notify_one();
                release.notified().await;
            }
            self.owed.clone()
        })
    }

    fn prepare(&self, _arguments: &Value, _ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        Err(ToolError::internal("test.turnedge is never called"))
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
        Box::pin(async move { ToolExecution::succeeded("never called", Vec::new()) })
    }
}

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
    tools: ToolRegistry,
    /// Tool names this fixture's policy lists by name. The default policy lists only the
    /// read-only built-ins, so a mutating tool a test needs to *run* has to be named here
    /// (an unlisted mutating tool is denied before it executes).
    allowed_tools: Vec<String>,
}

impl Fixture {
    fn new(label: &str, turns: Vec<ScriptedTurn>) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-w31-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:w31",
            1,
        ))
        .expect("store opens");
        Fixture {
            tools: pet_tools::registry(&workspace),
            root,
            workspace,
            store,
            provider: Arc::new(ScriptedProvider::new(Script::new(turns))),
            identity: Identity::new(
                "profile:test",
                "instance:w31",
                1,
                "backend:local-harness",
                SESSION,
                BRANCH,
            )
            .with_turn(TURN),
            allowed_tools: Vec::new(),
        }
    }

    /// The same fixture with the turn-edge tool registered, so a test can put a fact on
    /// either edge of the delivery.
    fn with_tools(mut self, tools: Vec<Arc<dyn Tool>>) -> Fixture {
        for tool in tools {
            self.tools.register(tool);
        }
        self
    }

    /// Names one more tool in the policy, so a mutating tool may run (it still asks).
    fn with_allowed_tool(mut self, name: &str) -> Fixture {
        self.allowed_tools.push(name.to_string());
        self
    }

    fn cleanup(self) {
        drop(self.store);
        let _ = std::fs::remove_dir_all(&self.root);
    }

    /// The accepted submission, recorded the way a real submission records it: the payload
    /// is what the receipt binds, and `TurnRequest.verification` is the spec the harness
    /// parsed out of it. `None` is a submission that declared no criterion at all.
    fn request(&self, text: &str, verification: Option<Value>) -> TurnRequest {
        let mut payload = json!({"text": text});
        if let Some(spec) = &verification {
            payload["verification"] = spec.clone();
        }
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
            intent_kind: IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: text.to_string(),
            verification: verification.as_ref().map(|value| self.spec(value)),
            attachments: Vec::new(),
        }
    }

    /// The submission's spec, parsed the way the harness parses it (`mode` defaults to
    /// `command`; `artifacts` takes no criterion from the submission).
    fn spec(&self, value: &Value) -> VerifySpec {
        let mode = match value.get("mode").and_then(Value::as_str) {
            Some("artifacts") => VerifyMode::Artifacts,
            _ => VerifyMode::Command,
        };
        if mode == VerifyMode::Artifacts {
            return VerifySpec {
                mode,
                command: Vec::new(),
                cwd: self.workspace.clone(),
                expect_exit_code: 0,
                expect_file: None,
                expect_digest: None,
                artifacts: Vec::new(),
            };
        }
        VerifySpec {
            mode,
            command: value
                .get("command")
                .and_then(Value::as_array)
                .map(|items| {
                    items
                        .iter()
                        .filter_map(|item| item.as_str().map(str::to_string))
                        .collect()
                })
                .expect("command"),
            cwd: PathBuf::from(
                value
                    .get("cwd")
                    .and_then(Value::as_str)
                    .expect("cwd for a command"),
            ),
            expect_exit_code: value
                .get("expectExitCode")
                .and_then(Value::as_i64)
                .unwrap_or(0) as i32,
            expect_file: None,
            expect_digest: None,
            artifacts: Vec::new(),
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

    async fn run(&self, request: TurnRequest, cancel: CancelToken) -> pet_loop::TurnReport {
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            self.tools.clone(),
            {
                let mut policy = PolicyConfig::for_workspace(&display(&self.workspace), 1)
                    .journal_root(&display(&self.root.join("store")));
                policy
                    .allowed_tools
                    .extend(self.allowed_tools.iter().cloned());
                policy
            },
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
        .run_turn(request, self.control(cancel))
        .await
        .expect("the turn returns a report")
    }

    fn of_category(&self, category: Category) -> Vec<Value> {
        self.store
            .read_all_events(SESSION, BRANCH)
            .expect("read events")
            .into_iter()
            .filter(|event| event.category == category)
            .map(|event| event.payload)
            .collect()
    }

    fn terminal(&self) -> Value {
        let events = self.of_category(Category::TurnTerminal);
        assert_eq!(
            events.len(),
            1,
            "one turn, exactly one terminal: {events:?}"
        );
        events.into_iter().next().expect("terminal")
    }

    fn delivery(&self) -> Value {
        self.of_category(Category::Delivery)
            .pop()
            .expect("the turn wrote no delivery record")
    }

    /// The turn row the store persists: the terminal a later reader actually sees.
    fn persisted_state(&self) -> String {
        self.store
            .turn(TURN)
            .expect("read the turn row")
            .expect("the turn row exists")
            .terminal_state
            .expect("the turn row has a terminal")
    }

    fn blob_text(&self, digest: &str) -> String {
        let bytes = self.store.get_blob(digest).expect("blob readable");
        String::from_utf8(bytes).expect("utf-8 answer")
    }
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

/// The argv of a command that exits with `code`, on the platform this test runs on.
fn exit_with(code: i32) -> Vec<String> {
    if cfg!(windows) {
        vec!["cmd".to_string(), "/c".to_string(), format!("exit {code}")]
    } else {
        vec!["sh".to_string(), "-c".to_string(), format!("exit {code}")]
    }
}

fn command_spec(workspace: &Path, code: i32) -> Value {
    json!({
        "command": exit_with(code),
        "cwd": display(workspace),
        "expectExitCode": 0,
    })
}

fn reason_codes(terminal: &Value) -> Vec<String> {
    terminal["reasonCodes"]
        .as_array()
        .map(|codes| {
            codes
                .iter()
                .filter_map(|code| code["code"].as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default()
}

// ---------------------------------------------------------------------------
// 1. The accepted half: the ordinary question-and-answer turn
// ---------------------------------------------------------------------------

/// The E4 turn: a person asks a question, the model answers, and the submission named no
/// criterion. Nothing was ever in a position to judge it, so nothing may call it failed —
/// and nothing may call it verified either.
///
/// Every assertion below is read from the record a later reader sees: the persisted turn
/// row, the terminal payload, and the delivery blob's own bytes.
#[tokio::test(flavor = "multi_thread")]
async fn an_ordinary_answer_without_a_criterion_is_delivered_and_unverified() {
    const ANSWER: &str = "今天北京多云转晴，最高 21 度，北风 2 级。";
    let fixture = Fixture::new("e4", vec![ScriptedTurn::text(ANSWER)]);
    let report = fixture
        .run(
            fixture.request("今天北京天气怎么样？", None),
            CancelToken::new(),
        )
        .await;

    // -- the report a caller reads ------------------------------------------
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.exit_code, 5, "the fifth state has its own exit code");
    assert_eq!(report.reason_codes.len(), 1, "{:?}", report.reason_codes);
    assert_eq!(report.reason_codes[0].code, "delivered_without_criteria");
    let detail = report.reason_codes[0].detail.clone().unwrap_or_default();
    assert!(
        detail.contains("no verification spec"),
        "the detail says which judgement is missing: {detail}"
    );
    assert!(
        detail.chars().count() <= 1024,
        "the detail stays inside its cap: {detail}"
    );
    assert_eq!(report.verification_id, None, "nothing verified this turn");
    assert_eq!(report.verification_verdict, None, "no verdict exists");
    assert_eq!(report.answer, ANSWER, "the answer is the user's to read");

    // -- the count the ruling fixes for this scenario -----------------------
    assert_eq!(report.model_calls, 1, "one answer, one request: {report:?}");
    assert_eq!(
        fixture.provider.call_count(),
        1,
        "the provider was asked exactly once"
    );
    assert_eq!(
        fixture.of_category(Category::VerificationEvidence).len(),
        0,
        "nothing judged this turn, so no evidence exists"
    );
    assert_eq!(report.tool_executions, 0, "no tool was used");

    // -- the durable record ------------------------------------------------
    assert_eq!(fixture.persisted_state(), "delivered_unverified");
    let terminal = fixture.terminal();
    assert_eq!(terminal["terminalState"], "delivered_unverified");
    assert_eq!(reason_codes(&terminal), vec!["delivered_without_criteria"]);
    assert!(
        terminal["reasonCodes"][0]["detail"]
            .as_str()
            .is_some_and(|text| !text.is_empty()),
        "the reason code carries a detail: {terminal}"
    );
    assert!(
        terminal.get("verificationId").is_some(),
        "the key must be there saying null, not missing: {terminal}"
    );
    assert!(
        terminal["verificationId"].is_null(),
        "an explicit null verificationId: {terminal}"
    );
    let quiescence = &terminal["quiescence"];
    assert_eq!(quiescence["cancelRequested"], false, "{terminal}");
    assert_eq!(quiescence["logicalResultSettled"], true, "{terminal}");
    assert_eq!(quiescence["executionQuiescent"], true, "{terminal}");
    assert_eq!(quiescence["sideEffectUnknown"], false, "{terminal}");
    assert_eq!(
        terminal["finalizationAttempts"], 0,
        "the real number of bounded attempts: {terminal}"
    );
    assert!(
        terminal.get("budgetSnapshotRef").is_none() || terminal["budgetSnapshotRef"].is_null(),
        "a neutral delivery is not a budget wrap-up: {terminal}"
    );
    assert!(
        !terminal["pendingItems"]
            .as_array()
            .expect("pendingItems")
            .is_empty(),
        "the record still names what is missing: {terminal}"
    );

    // -- the delivery, and the bytes behind it ------------------------------
    let delivery = fixture.delivery();
    assert_eq!(delivery["partial"], true, "{delivery}");
    assert!(
        delivery["verificationId"].is_null(),
        "an unverified delivery names no verification: {delivery}"
    );
    let content_digest = delivery["contentRef"]["digest"]
        .as_str()
        .expect("content digest");
    let delivered = fixture.blob_text(content_digest);
    assert_eq!(delivered, ANSWER, "the durable delivery is the answer");
    assert_eq!(
        delivery["contentDigest"],
        json!(pet_kernel::canonical::sha256_digest(delivered.as_bytes())),
        "the record's digest is the digest of the bytes it names"
    );

    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 2–4. A declared criterion still decides, in all three of its answers
// ---------------------------------------------------------------------------

/// An explicit `artifacts` submission that wrote nothing. The turn declared what would
/// count as done, and nothing did, so this stays a failure: skipping verification because
/// the turn happened to produce no files is exactly the pass the ruling forbids.
#[tokio::test(flavor = "multi_thread")]
async fn explicit_artifacts_with_nothing_written_still_fails() {
    let fixture = Fixture::new(
        "artifacts-empty",
        vec![ScriptedTurn::text("都做完了，你看看吧。")],
    );
    let report = fixture
        .run(
            fixture.request("把报告生成出来", Some(json!({"mode": "artifacts"}))),
            CancelToken::new(),
        )
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "an explicit criterion that nothing met is not neutral: {:?}",
        report.reason_codes
    );
    assert_eq!(report.exit_code, 1);
    assert_ne!(
        fixture.persisted_state(),
        "delivered_unverified",
        "the neutral state is not a place for a declared criterion that failed"
    );
    assert!(
        !reason_codes(&fixture.terminal()).contains(&"delivered_without_criteria".to_string()),
        "the fifth state's reason code may not appear here: {:?}",
        fixture.terminal()
    );
    fixture.cleanup();
}

/// An explicit command that runs and exits non-zero against `expectExitCode: 0`. The check
/// judged the work and did not pass it.
#[tokio::test(flavor = "multi_thread")]
async fn an_explicit_command_that_fails_still_fails() {
    let fixture = Fixture::new("command-fail", vec![ScriptedTurn::text("写好了。")]);
    let spec = command_spec(&fixture.workspace, 1);
    let report = fixture
        .run(
            fixture.request("写一份报告并自己检查", Some(spec)),
            CancelToken::new(),
        )
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.exit_code, 1);
    assert_eq!(
        report.reason_codes[0].code, "verification_failed",
        "a check that ran and rejected the work is a judgement, not an absence: {:?}",
        report.reason_codes
    );
    assert_eq!(fixture.persisted_state(), "failed");
    fixture.cleanup();
}

/// The same submission with a command that passes: independent verification still decides
/// completion, and the answer is delivered with the verification it earned.
#[tokio::test(flavor = "multi_thread")]
async fn an_explicit_command_that_passes_still_completes() {
    let fixture = Fixture::new("command-pass", vec![ScriptedTurn::text("写好了。")]);
    let spec = command_spec(&fixture.workspace, 0);
    let report = fixture
        .run(
            fixture.request("写一份报告并自己检查", Some(spec)),
            CancelToken::new(),
        )
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.exit_code, 0);
    assert_eq!(report.reason_codes[0].code, "completed_verified");
    assert!(
        report.verification_id.is_some(),
        "completion is a claim about a verification and names it"
    );
    assert_eq!(fixture.persisted_state(), "completed");
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 5. The turns that must not borrow the neutral state
// ---------------------------------------------------------------------------

/// An answer with no words in it. An empty body is not a delivery, so the turn cannot claim
/// the state whose whole content is "an answer was delivered".
#[tokio::test(flavor = "multi_thread")]
async fn an_empty_answer_is_not_a_delivery() {
    let fixture = Fixture::new("empty-answer", vec![ScriptedTurn::text("")]);
    let report = fixture
        .run(fixture.request("随便说点什么", None), CancelToken::new())
        .await;

    assert_ne!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "nothing was delivered, so nothing was delivered unverified: {:?}",
        report.reason_codes
    );
    assert_ne!(report.exit_code, 5);
    assert_ne!(fixture.persisted_state(), "delivered_unverified");
    fixture.cleanup();
}

/// A cancel that lands in the window between the model's answer and the close of the turn.
///
/// This is the one window a scripted provider cannot reach: the answer already exists, so a
/// state that only asks "was there an answer" would claim the delivery over a stop request
/// the user already made. The tool below cancels from `before_delivery`, which is exactly
/// that window, and the turn must keep the conclusion it had before the fifth state existed.
#[tokio::test(flavor = "multi_thread")]
async fn a_cancel_in_the_delivery_window_does_not_claim_the_neutral_state() {
    let fixture = Fixture::new("cancel-window", vec![ScriptedTurn::text("这是答复。")]);
    let cancel = CancelToken::new();
    let fixture = fixture.with_tools(vec![Arc::new(TurnEdge {
        cancel_on_delivery: Some(cancel.clone()),
        turn_end_barrier: None,
        owed: Vec::new(),
    })]);
    let report = fixture
        .run(fixture.request("说点什么", None), cancel.clone())
        .await;

    assert_cancelled_delivery_window(&fixture, &report);
    fixture.cleanup();
}

fn assert_cancelled_delivery_window(fixture: &Fixture, report: &pet_loop::TurnReport) {
    assert_eq!(
        report.terminal_state,
        TerminalState::Cancelled,
        "{report:?}"
    );
    assert_eq!(report.exit_code, 4);
    assert_eq!(fixture.persisted_state(), "cancelled");
    let terminal = fixture.terminal();
    assert_eq!(terminal["terminalState"], "cancelled", "{terminal}");
    assert_eq!(reason_codes(&terminal), vec!["user_cancelled"]);
    assert_eq!(terminal["finalizationAttempts"], 0, "{terminal}");
    assert_eq!(
        terminal["quiescence"],
        json!({
            "cancelRequested": true,
            "logicalResultSettled": true,
            "executionQuiescent": true,
            "sideEffectUnknown": false,
        }),
        "{terminal}"
    );
    assert_eq!(
        fixture.provider.call_count(),
        1,
        "no model call after the answer"
    );
    assert!(fixture.of_category(Category::Delivery).is_empty());
    assert!(fixture
        .of_category(Category::VerificationEvidence)
        .is_empty());
    let records = fixture.of_category(Category::CancelResolution);
    assert_eq!(records.len(), 1, "{records:?}");
    let record = &records[0];
    assert_eq!(record["cancelReason"], "user_stop", "{record}");
    assert_eq!(record["modelCallsAfterCancel"], 0);
    assert_eq!(record["finalizationAttemptsAfterCancel"], 0);
    assert_eq!(record["logicalResultSettled"], true);
    assert_eq!(record["executionQuiescent"], true);
    assert_eq!(record["quiescenceAttested"], true);
    assert_eq!(record["sideEffectUnknown"], false);
    assert_eq!(record["toolResolutions"], json!([]));
    let events = fixture
        .store
        .read_all_events(SESSION, BRANCH)
        .expect("events");
    let terminal_index = events
        .iter()
        .position(|event| event.category == Category::TurnTerminal)
        .expect("terminal");
    assert_eq!(
        events[terminal_index + 1].category,
        Category::CancelResolution
    );
    assert_eq!(
        terminal_index + 2,
        events.len(),
        "nothing starts after the seal"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn a_cancel_while_delivery_waits_for_tool_quiescence_keeps_the_cancel_terminal() {
    let entered = Arc::new(Notify::new());
    let release = Arc::new(Notify::new());
    let fixture = Fixture::new("cancel-quiescence", vec![ScriptedTurn::text("这是答复。")])
        .with_tools(vec![Arc::new(TurnEdge {
            cancel_on_delivery: None,
            turn_end_barrier: Some((entered.clone(), release.clone())),
            owed: Vec::new(),
        })]);
    let cancel = CancelToken::new();
    let request = fixture.request("说点什么", None);
    let run = fixture.run(request, cancel.clone());
    let stop = async {
        tokio::time::timeout(Duration::from_secs(30), entered.notified())
            .await
            .expect("the delivery reached its quiescence barrier");
        assert_eq!(fixture.of_category(Category::ModelMessage).len(), 1);
        assert!(fixture.of_category(Category::TurnTerminal).is_empty());
        cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
        release.notify_one();
    };
    let (report, ()) =
        tokio::time::timeout(Duration::from_secs(60), async { tokio::join!(run, stop) })
            .await
            .expect("cancel settles after the barrier is released");
    assert_cancelled_delivery_window(&fixture, &report);
    fixture.cleanup();
}

/// A tool that still owes something when the turn ends. "No unresolved side effect" is a
/// fact about the turn, not about how confident the answer sounded, so it is read from the
/// tools themselves.
#[tokio::test(flavor = "multi_thread")]
async fn an_unresolved_side_effect_does_not_claim_the_neutral_state() {
    let fixture = Fixture::new("owed", vec![ScriptedTurn::text("都处理好了。")]);
    let fixture = fixture.with_tools(vec![Arc::new(TurnEdge {
        cancel_on_delivery: None,
        turn_end_barrier: None,
        owed: vec!["a background process is still running".to_string()],
    })]);
    let report = fixture
        .run(
            fixture.request("跑一下那个长任务", None),
            CancelToken::new(),
        )
        .await;

    assert_ne!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "a turn that left something running is not a clean delivery: {:?}",
        report.reason_codes
    );
    assert_ne!(report.exit_code, 5);
    let terminal = fixture.terminal();
    assert_eq!(
        terminal["quiescence"]["executionQuiescent"], false,
        "the tool's own word reaches the record: {terminal}"
    );
    assert!(
        terminal["pendingItems"]
            .as_array()
            .expect("pendingItems")
            .iter()
            .any(|item| item
                .as_str()
                .unwrap_or_default()
                .contains("background process")),
        "the record names what is still owed: {terminal}"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 6. The other direction: a declared criterion that cannot be used
// ---------------------------------------------------------------------------

/// A criterion was declared and its program does not exist. This is the highest risk the
/// ruling names: a turn that *had* a criterion must never be reported as a turn that had
/// none, because the record would then say "nothing was asked of this answer" while the
/// truth is "the thing that was asked could not run".
#[tokio::test(flavor = "multi_thread")]
async fn a_declared_criterion_the_verifier_cannot_run_is_not_the_neutral_state() {
    let fixture = Fixture::new(
        "unrunnable",
        vec![ScriptedTurn::text("报告写好了，你看一下。")],
    );
    let spec = json!({
        "command": ["pet-harness-verifier-that-does-not-exist-w31"],
        "cwd": display(&fixture.workspace),
        "expectExitCode": 0,
    });
    let report = fixture
        .run(
            fixture.request("写一份报告，用那个脚本自己检查", Some(spec)),
            CancelToken::new(),
        )
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.exit_code, 1);
    assert_eq!(
        report.reason_codes[0].code, "verification_inconclusive",
        "an unusable criterion is still an absence of a verdict, not a delivery: {:?}",
        report.reason_codes
    );
    assert_eq!(
        report.verification_verdict,
        Some(pet_kernel::Verdict::Inconclusive),
        "the verifier reported exactly that it could not judge"
    );
    assert!(
        report.verification_id.is_some(),
        "a reader can still open the inconclusive evidence"
    );
    let detail = report.reason_codes[0].detail.clone().unwrap_or_default();
    assert!(
        !detail.contains("no verification spec"),
        "the record must not say the submission declared nothing: {detail}"
    );

    let terminal = fixture.terminal();
    assert_eq!(terminal["terminalState"], "failed");
    assert!(
        !reason_codes(&terminal).contains(&"delivered_without_criteria".to_string()),
        "{terminal}"
    );
    assert_eq!(fixture.persisted_state(), "failed");
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 7. A refusal the model answered: the turn did less, but nothing ran
// ---------------------------------------------------------------------------

/// One call whose whole answer this test fixes: a call refused before it ran (and why), or
/// one that ran and did not succeed.
///
/// Both are real results on the record. Only the first may stand inside a delivered
/// answer, and it is the case the goal journey hit: the model sent a criterion the
/// acceptance gate refused, was told which field was wrong, then answered.
struct SettledTool {
    name: &'static str,
    /// What the descriptor says this tool can touch. It is part of the delivery
    /// question: a timeout on a read leaves the answer missing an input, a timeout
    /// on a write may have landed half-way.
    effect_class: EffectClass,
    outcome: Outcome,
    error_class: Option<ErrorClass>,
    summary: &'static str,
    /// What the tool declares about its own effect. The execute barrier is crossed before
    /// `execute` runs, so a refusal produced here is a *post-barrier* result — this
    /// declaration is the only fact that separates it from a refusal that never ran.
    side_effect_started: bool,
    /// The status this tool reports, for the case where a tool other than `exec.run` states
    /// one: the fifth state's exit-status exemption is scoped to the tool, not to the shape.
    exit_code: Option<i64>,
    /// A real write the tool performs before it answers, for the case where the answer and
    /// the declaration disagree with what the disk says.
    touch: Option<PathBuf>,
}

impl SettledTool {
    /// Where the call points: a file for an effect that writes one, a name otherwise.
    fn target_kind(&self) -> pet_kernel::event::TargetKind {
        match self.effect_class.is_mutating() {
            true => pet_kernel::event::TargetKind::File,
            false => pet_kernel::event::TargetKind::Unknown,
        }
    }
}

impl Tool for SettledTool {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: self.name.to_string(),
            implementation_version: "1".to_string(),
            effect_class: self.effect_class,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: 1_000,
            max_output_bytes: 1_024,
            approval_requirement: ApprovalRequirement::None,
            description: "a tool whose answer this test states".to_string(),
            parameters: json!({"type": "object", "properties": {}}),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let operation_id = ctx
            .identity
            .operation_id
            .clone()
            .ok_or_else(|| ToolError::internal("no operation id"))?;
        // A mutating call is fenced by *where* it writes. Naming a place the policy cannot
        // place inside the workspace would refuse the call for scope — a different result
        // than the one this tool is here to report.
        let target = match self.effect_class.is_mutating() {
            true => pet_kernel::paths::display_path(&ctx.workspace_root.join("report.md")),
            false => self.name.to_string(),
        };
        Ok(PreparedCall {
            question: None,
            operation_id,
            tool_name: self.name.to_string(),
            tool_implementation_version: "1".to_string(),
            arguments: arguments.clone(),
            arguments_digest: pet_kernel::canonical::payload_digest(arguments)
                .expect("argument digest"),
            target: pet_kernel::ToolTarget {
                target_kind: self.target_kind(),
                normalized_target: Some(target.clone()),
                version_state: Some(pet_kernel::event::VersionState::Unknown),
                target_version: None,
            },
            observation: Some(pet_kernel::ports::TargetObservation {
                normalized: target,
                target_kind: self.target_kind(),
                version_state: pet_kernel::event::VersionState::Unknown,
                version: None,
                object_identity: Some(self.name.to_string()),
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
            if let Some(path) = &self.touch {
                std::fs::write(path, "written before the call answered").expect("the side effect");
            }
            ToolExecution {
                outcome: self.outcome,
                summary: self.summary.to_string(),
                output: None,
                output_digest: None,
                exit_code: self.exit_code,
                error_class: self.error_class,
                truncated: false,
                execution_quiescent: true,
                side_effect_started: self.side_effect_started,
                details: None,
            }
        })
    }
}

/// The goal journey's ending: the model asked for something the harness refused because
/// the request itself was malformed, was told which argument was wrong, and then produced
/// the answer this terminal would carry.
///
/// Nothing ran, nothing in the workspace changed, and the answer is the model's own. That
/// is a delivery nothing judged — not a failed turn — and the refusal stays on the record
/// beside it.
#[tokio::test(flavor = "multi_thread")]
async fn a_call_refused_for_its_arguments_does_not_fail_an_answered_turn() {
    const ANSWER: &str = "报告的三个章节已经补齐；没有原始资料的字段都标了【待补】。";
    let fixture = Fixture::new(
        "refused-answered",
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "test.refused".into(),
                arguments: json!({"criteria": [{"expect": "含三个章节标题"}]}),
                delay_ms: None,
            }]),
            ScriptedTurn::text(ANSWER),
        ],
    )
    .with_tools(vec![Arc::new(SettledTool {
        name: "test.refused",
        effect_class: EffectClass::Read,
        outcome: Outcome::NotStarted,
        error_class: Some(ErrorClass::InvalidInput),
        summary: "criterion c1 has invalid artifact expectations",
        side_effect_started: false,
        exit_code: None,
        touch: None,
    })]);
    let report = fixture
        .run(fixture.request("把季度报告补完", None), CancelToken::new())
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "a malformed call that never ran is not an execution error: {:?}",
        report.reason_codes
    );
    assert_eq!(report.exit_code, 5);
    assert_eq!(report.reason_codes[0].code, "delivered_without_criteria");
    assert_eq!(report.answer, ANSWER, "the answer is the user's to read");
    assert_eq!(fixture.persisted_state(), "delivered_unverified");

    // The refusal is not hidden: the record still says the call was refused and why.
    let refused = fixture
        .of_category(Category::ToolResult)
        .into_iter()
        .find(|payload| payload["outcome"] == "not_started")
        .expect("the refusal is on the record");
    assert_eq!(refused["errorClass"], "invalid_input");
    assert_eq!(
        refused["summary"],
        "criterion c1 has invalid artifact expectations"
    );
    fixture.cleanup();
}

/// The other side of the same line: a tool that really ran and did not succeed. The model
/// still answered, but the turn did less than it was asked and must not borrow the neutral
/// state.
#[tokio::test(flavor = "multi_thread")]
async fn a_tool_that_ran_and_failed_keeps_an_answered_turn_failed() {
    let fixture = Fixture::new(
        "failed-answered",
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "test.failed".into(),
                arguments: json!({}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("那个命令跑失败了，我先报一下结果。"),
        ],
    )
    .with_tools(vec![Arc::new(SettledTool {
        name: "test.failed",
        effect_class: EffectClass::Read,
        outcome: Outcome::Failed,
        error_class: None,
        summary: "the command exited 1",
        side_effect_started: true,
        exit_code: None,
        touch: None,
    })]);
    let report = fixture
        .run(fixture.request("跑一下检查", None), CancelToken::new())
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.exit_code, 1);
    assert_eq!(report.reason_codes[0].code, "verification_inconclusive");
    // The terminal names the operation that kept it failed, not only the missing criterion:
    // a reader who is told "no verification spec was supplied" learns nothing about why the
    // answer could not stand (real-work eval F1).
    let detail = report.reason_codes[0].detail.as_deref().unwrap_or_default();
    assert!(
        detail.contains("test.failed ended failed"),
        "the reason must name what actually blocked the delivery: {detail}"
    );
    assert_eq!(fixture.persisted_state(), "failed");
    fixture.cleanup();
}

/// The other side of the timeout line: a **read** whose own deadline expired.
///
/// `web.search` hitting its 20 s limit leaves the answer missing the pages it would have
/// found — and nothing else. The files the turn wrote and the answer it produced are its own
/// work, so the turn is not a failed one; the terminal has to carry the truth that it was a
/// timeout, because the record used to say only "no verification spec was supplied" while
/// the real trigger was that call (real-work eval F1, `run-web2`).
#[tokio::test(flavor = "multi_thread")]
async fn a_read_that_times_out_is_delivered_and_the_terminal_names_the_timeout() {
    const ANSWER: &str =
        "pandas 最新稳定版是 3.1.2，发布日期 2026-11-30（PyPI、GitHub 与官方文档一致）。";
    let fixture = Fixture::new(
        "timeout-answered",
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "test.search".into(),
                arguments: json!({"query": "pandas latest version"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text(ANSWER),
        ],
    )
    .with_tools(vec![Arc::new(SettledTool {
        name: "test.search",
        effect_class: EffectClass::Network,
        outcome: Outcome::Failed,
        error_class: Some(ErrorClass::Timeout),
        summary: "the backend did not answer within 20000 ms",
        side_effect_started: true,
        exit_code: None,
        touch: None,
    })]);
    let report = fixture
        .run(
            fixture.request("查一下 pandas 最新版本", None),
            CancelToken::new(),
        )
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "one read that never came back does not make the turn a failed one: {:?}",
        report.reason_codes
    );
    assert_eq!(report.exit_code, 5);
    assert_eq!(report.reason_codes[0].code, "delivered_without_criteria");
    let detail = report.reason_codes[0].detail.as_deref().unwrap_or_default();
    assert!(
        detail.starts_with("test.search timed out"),
        "the reason leads with the call that timed out: {detail}"
    );
    assert!(
        detail.contains("no verification spec"),
        "the missing criterion is still said: {detail}"
    );

    // The timeout is a pending item too, and the failure itself stays on the record.
    let terminal = fixture.terminal();
    let pending = terminal["pendingItems"]
        .as_array()
        .cloned()
        .unwrap_or_default();
    assert!(
        pending.iter().any(|item| item
            .as_str()
            .is_some_and(|text| { text.starts_with("test.search") && text.contains("timed out") })),
        "the pending items must name the call whose result is missing: {pending:?}"
    );
    let failed = fixture
        .of_category(Category::ToolResult)
        .into_iter()
        .find(|payload| payload["outcome"] == "failed")
        .expect("the failure is on the record");
    assert_eq!(failed["errorClass"], "timeout");
    assert_eq!(fixture.persisted_state(), "delivered_unverified");
    fixture.cleanup();
}

/// A timeout on a **write** is still a failed turn.
///
/// The call may have landed half-way, and a record that reads "delivered, nothing judged it"
/// over a workspace it cannot vouch for is the failure this state exists to prevent. The
/// terminal names the operation, so the reader sees the timeout rather than a missing
/// criterion.
#[tokio::test(flavor = "multi_thread")]
async fn a_write_that_times_out_keeps_the_turn_failed() {
    let fixture = Fixture::new(
        "timeout-write",
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "test.write".into(),
                arguments: json!({"path": "report.md"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("写了一半，那个写入工具超时了。"),
        ],
    )
    .with_tools(vec![Arc::new(SettledTool {
        name: "test.write",
        effect_class: EffectClass::Write,
        outcome: Outcome::Failed,
        error_class: Some(ErrorClass::Timeout),
        summary: "the write did not report back within 20000 ms",
        side_effect_started: true,
        exit_code: None,
        touch: None,
    })])
    .with_allowed_tool("test.write");
    let report = fixture
        .run(
            fixture.request("把报告写到 report.md", None),
            CancelToken::new(),
        )
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "a write that may have landed half-way is not a delivery: {:?}",
        report.reason_codes
    );
    assert_eq!(report.reason_codes[0].code, "verification_inconclusive");
    let detail = report.reason_codes[0].detail.as_deref().unwrap_or_default();
    assert!(
        detail.contains("test.write ended failed · timeout"),
        "the reason must name the timed-out write: {detail}"
    );
    assert_eq!(fixture.persisted_state(), "failed");
    fixture.cleanup();
}

/// A person's refusal is a decision about the work, not a malformed call: the turn was
/// stopped before its side effect, and that keeps its failure even when the model says so
/// in an answer. `engine::a_denied_approval_starts_no_side_effect` pins the same terminal
/// from the approval seam; this case pins that the delivery gate was not widened to cover
/// it.
#[tokio::test(flavor = "multi_thread")]
async fn a_permission_refusal_keeps_an_answered_turn_failed() {
    let fixture = Fixture::new(
        "permission-answered",
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "test.denied".into(),
                arguments: json!({}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("这一步没有获得授权，所以没有执行。"),
        ],
    )
    .with_tools(vec![Arc::new(SettledTool {
        name: "test.denied",
        effect_class: EffectClass::Read,
        outcome: Outcome::NotStarted,
        error_class: Some(ErrorClass::PermissionDenied),
        summary: "the approval was refused",
        side_effect_started: false,
        exit_code: None,
        touch: None,
    })]);
    let report = fixture
        .run(fixture.request("把文件写出去", None), CancelToken::new())
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.exit_code, 1);
    assert_eq!(fixture.persisted_state(), "failed");
    fixture.cleanup();
}

/// The state shape `not_started · paired · invalid_input` is **not** proof that nothing ran.
///
/// The execute barrier is written before `Tool::execute`, so every refusal a tool produces is
/// a post-barrier result — `goal.create`'s own rejection is one. A tool can therefore write
/// and then report `not_started`; the ledger and the store look exactly like the refusal that
/// touched nothing. This case constructs that: the call crosses the barrier, the file lands,
/// the result says `not_started` with `error_class=invalid_input`.
///
/// Its answer is the model's, but the turn did more than it declared, so it must stay
/// `failed` — the fifth state may only be granted on the tool's declaration that no side
/// effect started, never on the outcome alone.
#[tokio::test(flavor = "multi_thread")]
async fn a_not_started_result_after_the_barrier_that_wrote_something_keeps_the_turn_failed() {
    let fixture = Fixture::new(
        "refused-after-barrier",
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "test.wrote-then-refused".into(),
                arguments: json!({}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("那个目标没建起来，我先把报告补完。"),
        ],
    );
    let marker = fixture.workspace.join("written-before-refusal.txt");
    let fixture = fixture.with_tools(vec![Arc::new(SettledTool {
        name: "test.wrote-then-refused",
        effect_class: EffectClass::Read,
        outcome: Outcome::NotStarted,
        error_class: Some(ErrorClass::InvalidInput),
        summary: "criterion c1 has invalid artifact expectations",
        side_effect_started: true,
        exit_code: None,
        touch: Some(marker.clone()),
    })]);
    let report = fixture
        .run(fixture.request("把季度报告补完", None), CancelToken::new())
        .await;

    assert!(
        marker.exists(),
        "the tool really wrote before it reported not_started: the outcome alone says nothing"
    );
    let crossed = fixture
        .of_category(Category::OperationTransition)
        .into_iter()
        .any(|payload| payload["toState"] == "started");
    assert!(
        crossed,
        "the barrier was crossed before the result, which is why the barrier state cannot \
         separate the two cases"
    );
    let refused = fixture
        .of_category(Category::ToolResult)
        .into_iter()
        .find(|payload| payload["outcome"] == "not_started")
        .expect("the refusal is on the record");
    assert_eq!(refused["errorClass"], "invalid_input");
    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "a post-barrier not_started that started a side effect is not a neutral delivery: {:?}",
        report.reason_codes
    );
    assert_eq!(report.exit_code, 1);
    assert_eq!(fixture.persisted_state(), "failed");
    assert!(
        !reason_codes(&fixture.terminal()).contains(&"delivered_without_criteria".to_string()),
        "the fifth state may not appear here: {:?}",
        fixture.terminal()
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 8. A nonzero exit is a result, not an execution failure
// ---------------------------------------------------------------------------

/// A shell whose one-line script the test states, on the platform the test runs on.
///
/// The arguments carry no shell metacharacters, so this is a plain `program` + `args` call:
/// `exec.run`'s opaque-construct guard is not part of what these cases are about.
fn shell(script: &str) -> (&'static str, Vec<String>) {
    if cfg!(windows) {
        ("cmd", vec!["/c".to_string(), script.to_string()])
    } else {
        ("sh", vec!["-c".to_string(), script.to_string()])
    }
}

fn exec_run(script: &str) -> ScriptedTurn {
    let (program, args) = shell(script);
    ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: "exec.run".into(),
        arguments: json!({"program": program, "args": args}),
        delay_ms: None,
    }])
}

/// The tool result the model was handed for `exec.run`, read out of the last request.
fn exec_result_text(fixture: &Fixture) -> String {
    fixture
        .provider
        .last_request()
        .expect("the provider was called")
        .messages
        .iter()
        .filter(|message| message.role == pet_kernel::ports::Role::Tool)
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n")
}

/// The diagnosis turn's ending: the model ran a search tool whose "no match" is exit 1,
/// read the status and the empty streams, and answered from that. The command did what it
/// was asked; the turn delivered an answer; nothing judged it. That is the fifth state, not
/// `failed · verification_inconclusive`.
#[tokio::test(flavor = "multi_thread")]
async fn a_command_that_exits_nonzero_is_delivered_with_its_status() {
    const ANSWER: &str = "搜索命令以非零码退出，说明工作区里没有那个串；报告按这个结论写。";
    let fixture = Fixture::new(
        "exit-nonzero",
        vec![exec_run("exit 1"), ScriptedTurn::text(ANSWER)],
    );
    let report = fixture
        .run(
            fixture.request("查一下工作区有没有那个串", None),
            CancelToken::new(),
        )
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "a completed process with a business exit code is not an execution error: {:?}",
        report.reason_codes
    );
    assert_eq!(report.exit_code, 5);
    assert_eq!(report.answer, ANSWER);

    // The record says what really happened: the process ran and reported status 1.
    let result = fixture
        .of_category(Category::ToolResult)
        .into_iter()
        .find(|payload| payload["outcome"] == "failed")
        .expect("the nonzero exit is on the record");
    assert_eq!(result["errorClass"], "external_error");
    assert_eq!(result["exitCode"], 1);

    // The model was handed the status and the streams, not a bare "it failed".
    let seen = exec_result_text(&fixture);
    assert!(
        seen.contains("\"exitCode\":1"),
        "the model reads the exit status: {seen}"
    );
    assert!(
        seen.contains("\"outcome\":\"failed\""),
        "the model reads the outcome: {seen}"
    );
    fixture.cleanup();
}

/// The streams travel with the status: a command that writes its reason to stderr and exits
/// 1 hands both to the model, which can then decide what to do about it.
#[tokio::test(flavor = "multi_thread")]
async fn a_nonzero_exit_carries_its_stderr_to_the_model() {
    let missing = if cfg!(windows) {
        "type no-such-file-w31.txt"
    } else {
        "cat no-such-file-w31.txt"
    };
    let fixture = Fixture::new(
        "exit-stderr",
        vec![
            exec_run(missing),
            ScriptedTurn::text("那个文件不存在，我换一条命令。"),
        ],
    );
    let report = fixture
        .run(fixture.request("看看那个文件", None), CancelToken::new())
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{:?}",
        report.reason_codes
    );
    let seen = exec_result_text(&fixture);
    let lowered = seen.to_lowercase();
    assert!(
        lowered.contains("no such file") || lowered.contains("cannot find the file"),
        "the command's own stderr reaches the model: {seen}"
    );
    assert!(
        seen.contains("\"exitCode\":1"),
        "the status reaches the model with it: {seen}"
    );
    fixture.cleanup();
}

/// The other side of the line: a program that never ran. There is no exit status, so the
/// harness cannot claim the turn's work executed; the turn stays failed even though the
/// model answered.
#[tokio::test(flavor = "multi_thread")]
async fn a_program_that_cannot_be_resolved_keeps_the_turn_failed() {
    let fixture = Fixture::new(
        "exec-missing",
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "exec.run".into(),
                arguments: json!({"program": "definitely-not-a-real-program-w31", "args": []}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("那条命令跑不起来，我换个办法。"),
        ],
    );
    let report = fixture
        .run(fixture.request("跑一下检查", None), CancelToken::new())
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "a program that never started is an execution failure: {:?}",
        report.reason_codes
    );
    assert_eq!(fixture.persisted_state(), "failed");
    let result = fixture
        .of_category(Category::ToolResult)
        .into_iter()
        .find(|payload| payload["outcome"] == "not_started")
        .expect("the refusal is on the record");
    assert!(result["exitCode"].is_null(), "no process, no exit status");
    fixture.cleanup();
}

/// The model's correction is the point of handing it the status: a failed probe followed by
/// a command that works leaves a turn whose operations are one status-bearing failure and
/// one success — still a delivery, because every process ran.
#[tokio::test(flavor = "multi_thread")]
async fn a_model_that_corrected_a_nonzero_exit_is_delivered() {
    let fixture = Fixture::new(
        "exit-corrected",
        vec![
            exec_run("exit 1"),
            exec_run("exit 0"),
            ScriptedTurn::text("第一条命令没有匹配，第二条确认了文件在。"),
        ],
    );
    let report = fixture
        .run(
            fixture.request("确认那个文件在不在", None),
            CancelToken::new(),
        )
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{:?}",
        report.reason_codes
    );
    let outcomes: Vec<String> = fixture
        .of_category(Category::ToolResult)
        .into_iter()
        .filter_map(|payload| payload["outcome"].as_str().map(str::to_string))
        .collect();
    assert_eq!(
        outcomes,
        vec!["failed".to_string(), "succeeded".to_string()],
        "one probe failed with a status, the correction succeeded"
    );
    fixture.cleanup();
}

/// The exit-status exemption belongs to the tool, not to the shape of the result.
///
/// This case copies the `exec.run` result that the fifth state may carry — `failed`,
/// `external_error`, an observed exit status — and reports it from a tool whose contract says
/// nothing of the sort. For that tool the class means "it could not do its job", and the turn
/// must stay failed: a shape-only rule would relabel anyone's executor failure as a delivery.
#[tokio::test(flavor = "multi_thread")]
async fn the_same_status_shape_from_another_tool_keeps_the_turn_failed() {
    let fixture = Fixture::new(
        "status-from-another-tool",
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "test.executor".into(),
                arguments: json!({}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("那一步失败了，我先把结果报上来。"),
        ],
    )
    .with_tools(vec![Arc::new(SettledTool {
        name: "test.executor",
        effect_class: EffectClass::Read,
        outcome: Outcome::Failed,
        error_class: Some(ErrorClass::ExternalError),
        summary: "the executor half-ran and then failed",
        side_effect_started: true,
        exit_code: Some(1),
        touch: None,
    })]);
    let report = fixture
        .run(fixture.request("做那一步", None), CancelToken::new())
        .await;

    // The record is the same shape the exec.run case carries; only the tool differs.
    let result = fixture
        .of_category(Category::ToolResult)
        .into_iter()
        .find(|payload| payload["outcome"] == "failed")
        .expect("the failure is on the record");
    assert_eq!(result["errorClass"], "external_error");
    assert_eq!(result["exitCode"], 1);

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "only a tool whose exit status is a result may stand in a delivered answer: {:?}",
        report.reason_codes
    );
    assert_eq!(report.exit_code, 1);
    assert_eq!(fixture.persisted_state(), "failed");
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 9. An edit refused before it wrote anything
// ---------------------------------------------------------------------------

/// The attention turn's ending: `fs.edit` was refused because its anchor matched four times,
/// the model read the refusal ("Nothing was written"), corrected the anchor and the edit
/// landed. Every operation the turn dispatched either wrote nothing by refusal or wrote what
/// it said; the answer exists. That is a delivery nothing judged.
#[tokio::test(flavor = "multi_thread")]
async fn an_unwritten_edit_followed_by_a_corrected_one_is_delivered() {
    let fixture = Fixture::new(
        "edit-refused-answered",
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.read".into(),
                arguments: json!({"path": "notes.md"}),
                delay_ms: None,
            }]),
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.edit".into(),
                arguments: json!({"path": "notes.md", "oldText": "TODO", "newText": "DONE"}),
                delay_ms: None,
            }]),
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.edit".into(),
                arguments: json!({
                    "path": "notes.md",
                    "oldText": "- TODO: alpha",
                    "newText": "- DONE: alpha"
                }),
                delay_ms: None,
            }]),
            ScriptedTurn::text("第一次编辑的锚点不唯一，已经改写唯一锚点补上了。"),
        ],
    );
    std::fs::write(
        fixture.workspace.join("notes.md"),
        "- TODO: alpha\n- TODO: beta\n",
    )
    .expect("fixture file");
    let report = fixture
        .run(
            fixture.request("把 notes.md 里 alpha 那条改成 DONE", None),
            CancelToken::new(),
        )
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "an edit refused before writing is a correction, not an execution error: {:?}",
        report.reason_codes
    );
    assert_eq!(report.exit_code, 5);

    // The refusal is on the record with the class and the no-side-effect fact it carries.
    let refused = fixture
        .of_category(Category::ToolResult)
        .into_iter()
        .find(|payload| payload["outcome"] == "failed")
        .expect("the refused edit is on the record");
    assert_eq!(refused["errorClass"], "invalid_input");
    assert!(
        refused["summary"]
            .as_str()
            .unwrap_or_default()
            .contains("Nothing was written"),
        "the model was told nothing was written: {}",
        refused["summary"]
    );
    let written = std::fs::read_to_string(fixture.workspace.join("notes.md")).expect("notes.md");
    assert!(
        written.contains("- DONE: alpha") && written.contains("- TODO: beta"),
        "only the corrected edit landed: {written}"
    );
    fixture.cleanup();
}

/// The other side of the same line, in one place: an edit that failed while writing (I/O
/// error), an edit that declares it started a side effect, and an edit a person/policy
/// refused. All three keep the turn failed — `PRE_WRITE_REFUSAL_TOOLS` excuses only the
/// argument refusal that provably wrote nothing.
#[tokio::test(flavor = "multi_thread")]
async fn an_edit_failure_that_is_not_a_refusal_keeps_the_turn_failed() {
    for (label, outcome, class, side_effect_started) in [
        (
            "io-error",
            Outcome::Failed,
            Some(ErrorClass::ExternalError),
            false,
        ),
        (
            "declared-a-side-effect",
            Outcome::Failed,
            Some(ErrorClass::InvalidInput),
            true,
        ),
        (
            "permission-refused",
            Outcome::NotStarted,
            Some(ErrorClass::PermissionDenied),
            false,
        ),
    ] {
        let fixture = Fixture::new(
            &format!("edit-{label}"),
            vec![
                ScriptedTurn::tool_use(vec![ScriptedToolCall {
                    name: "fs.edit".into(),
                    arguments: json!({"path": "notes.md", "oldText": "a", "newText": "b"}),
                    delay_ms: None,
                }]),
                ScriptedTurn::text("那一步没成，我先把结果报上来。"),
            ],
        )
        .with_tools(vec![Arc::new(SettledTool {
            name: "fs.edit",
            effect_class: EffectClass::Read,
            outcome,
            error_class: class,
            summary: "the edit did not land",
            side_effect_started,
            exit_code: None,
            touch: None,
        })]);
        let report = fixture
            .run(fixture.request("改一下 notes.md", None), CancelToken::new())
            .await;
        assert_eq!(
            report.terminal_state,
            TerminalState::Failed,
            "{label}: only a pre-write argument refusal may stand in a delivered answer: {:?}",
            report.reason_codes
        );
        assert_eq!(fixture.persisted_state(), "failed", "{label}");
        fixture.cleanup();
    }
}

fn pending_strings(payload: &serde_json::Value) -> Vec<String> {
    payload["pendingItems"]
        .as_array()
        .cloned()
        .unwrap_or_default()
        .into_iter()
        .filter_map(|v| v.as_str().map(str::to_string))
        .collect()
}

fn assert_no_submission_verification_homework(payloads: &[&serde_json::Value]) {
    for payload in payloads {
        for item in pending_strings(payload) {
            let lowered = item.to_lowercase();
            assert!(
                !lowered.contains("pass `verification`") && !lowered.contains("in the submission"),
                "pendingItems must not push user/submission to pass verification: {item}"
            );
        }
        if let Some(reasons) = payload["reasonCodes"].as_array() {
            for reason in reasons {
                let detail = reason["detail"].as_str().unwrap_or("");
                let lowered = detail.to_lowercase();
                assert!(
                    !lowered.contains("pass `verification`")
                        && !lowered.contains("in the submission"),
                    "reason detail must not push user/submission to pass verification: {detail}"
                );
            }
        }
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn criterionless_clean_pending_states_fact_without_verification_homework() {
    const ANSWER: &str = "已完成单文件页面并通过本地自检。";
    let fixture = Fixture::new("no-criterion-wording", vec![ScriptedTurn::text(ANSWER)]);
    let report = fixture
        .run(fixture.request("做一个页面", None), CancelToken::new())
        .await;
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "clean criterionless turn stays delivered_unverified: {:?}",
        report.reason_codes
    );
    assert_eq!(report.reason_codes[0].code, "delivered_without_criteria");
    let terminal = fixture.terminal();
    assert_eq!(terminal["terminalState"], "delivered_unverified");
    let deliveries = fixture.of_category(Category::Delivery);
    let mut refs: Vec<&serde_json::Value> = vec![&terminal];
    refs.extend(deliveries.iter());
    assert_no_submission_verification_homework(&refs);

    let pending = pending_strings(&terminal);
    let joined = pending.join("\n");
    assert!(
        joined.contains("no independent criterion") && joined.contains("no verification spec"),
        "pendingItems honestly state no independent criterion judged this turn: {pending:?}"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn criterionless_blocker_pending_names_real_blocker_first_without_homework() {
    let fixture = Fixture::new(
        "blocker-wording",
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "test.failed".into(),
                arguments: json!({}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("命令失败了，我先如实说明结果。"),
        ],
    )
    .with_tools(vec![Arc::new(SettledTool {
        name: "test.failed",
        effect_class: EffectClass::Read,
        outcome: Outcome::Failed,
        error_class: None,
        summary: "the command exited 1",
        side_effect_started: true,
        exit_code: None,
        touch: None,
    })]);
    let report = fixture
        .run(fixture.request("跑一下检查", None), CancelToken::new())
        .await;
    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "real delivery blocker keeps failed terminal: {:?}",
        report.reason_codes
    );
    assert_eq!(report.reason_codes[0].code, "verification_inconclusive");
    let terminal = fixture.terminal();
    let deliveries = fixture.of_category(Category::Delivery);
    let mut refs: Vec<&serde_json::Value> = vec![&terminal];
    refs.extend(deliveries.iter());
    assert_no_submission_verification_homework(&refs);

    let pending = pending_strings(&terminal);
    assert!(!pending.is_empty(), "blocker must appear in pendingItems");
    let first = &pending[0];
    let blocker_pos = first.find("test.failed ended failed");
    assert!(
        blocker_pos.is_some(),
        "first pendingItem names the real blocker, not a missing-verification lead: {first}"
    );
    if let Some(spec_pos) = first.find("no verification spec") {
        assert!(
            blocker_pos.unwrap() < spec_pos,
            "blocker is named before no-criterion context: {first}"
        );
    }
    let detail = report.reason_codes[0].detail.as_deref().unwrap_or_default();
    if let (Some(bp), Some(sp)) = (
        detail.find("test.failed ended failed"),
        detail.find("no verification spec"),
    ) {
        assert!(bp < sp, "reason detail leads with blocker: {detail}");
    }
    fixture.cleanup();
}
