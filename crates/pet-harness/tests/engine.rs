//! Turn-engine tests: the vertical slice itself.
//!
//! Each test drives the real store, the real tools and the scripted provider; the
//! assertions are about what the harness *did* (call counts, event order, terminal
//! state, cancellation timing), not about what it claims.

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::{
    Category, EventEnvelope, OperationState, Outcome, PairState, Stage, TerminalState, Verdict,
};
use pet_kernel::ports::{
    AcceptanceReceipt, ApprovalRequirement, PermissionMode, Provider, ProviderRequest,
    ProviderSink, Role, Tool, ToolRegistry,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, SteeringInput,
    SteeringQueue, TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{NewEvent, Store, StoreOptions};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-loop-{label}-{}-{}",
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

struct Fixture {
    root: PathBuf,
    store: Store,
    runner: TurnRunner,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
    workspace: PathBuf,
}

fn fixture(label: &str, script: Script, interactive: bool) -> Fixture {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:engine",
        1,
    ))
    .expect("store opens");
    let policy = PolicyConfig::for_workspace(&display(&workspace), 1)
        .journal_root(&display(&root.join("store")));
    let provider = Arc::new(ScriptedProvider::new(script));
    let loop_config = LoopConfig {
        provider_id: provider.script().provider_id.clone(),
        model_id: provider.script().model_id.clone(),
        interactive,
        ui_available: interactive,
        mode: if interactive {
            PermissionMode::Interactive
        } else {
            PermissionMode::NonInteractive
        },
        ..LoopConfig::default()
    };
    let runner = TurnRunner::new(
        store.clone(),
        provider.clone(),
        // The probe this fixture's scripts cancel is not in the production set (H0-B14):
        // a test that needs it asks for the test registry by name.
        pet_tools::test_registry(&workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        loop_config,
    );
    let identity = Identity::new(
        "profile:test",
        "instance:engine",
        1,
        "backend:local-harness",
        "session:s1",
        "branch:b1",
    )
    .with_turn("turn:t1");
    Fixture {
        root,
        store,
        runner,
        provider,
        identity,
        workspace,
    }
}

impl Fixture {
    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }

    fn control(&self, cancel: CancelToken) -> TurnControl {
        TurnControl {
            cancel,
            display: Arc::new(pet_loop::NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    fn request(&self, text: &str, verification: Option<Value>) -> TurnRequest {
        let payload = json!({"text": text, "verification": verification});
        let receipt = self.accept(&payload);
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

    /// One turn on an arbitrary branch and turn id, with a submission id of its own so a
    /// forked child is not read as a replay of the parent's submission.
    fn request_on(&self, identity: &Identity, label: &str, text: &str) -> TurnRequest {
        let payload = json!({"text": text, "verification": Value::Null});
        let submission_id = format!("submission:{label}");
        let dedup = DedupKey::from_identity(identity, &submission_id);
        let receipt = match self
            .store
            .accept_submission(&dedup, &payload, &format!("receipt:{label}"), None)
            .expect("accept")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        };
        TurnRequest {
            identity: identity.clone(),
            submission_id,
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

    fn accept(&self, payload: &Value) -> AcceptanceReceipt {
        let dedup = DedupKey::from_identity(&self.identity, "submission:sub1");
        match self
            .store
            .accept_submission(&dedup, payload, "receipt:r1", None)
            .expect("accept")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        }
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
    }

    fn categories(&self) -> Vec<Category> {
        self.events().iter().map(|event| event.category).collect()
    }
}

fn parse_spec(value: &Value) -> pet_kernel::VerifySpec {
    pet_kernel::VerifySpec {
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
        expect_file: value
            .get("expectFile")
            .and_then(|path| path.as_str())
            .map(PathBuf::from),
        expect_digest: value
            .get("expectDigest")
            .and_then(|digest| digest.as_str())
            .map(str::to_string),
        artifacts: Vec::new(),
    }
}

/// The verification argv is executed verbatim, so it uses the OS-native form the
/// shell needs (`cmd` does not accept `/` separators in `type`).
fn verification_for(file: &Path, content: &str) -> Value {
    let workspace = file.parent().expect("parent");
    let native = pet_kernel::paths::native_path(&display(file));
    json!({
        "command": ["cmd", "/c", "type", native],
        "cwd": display(workspace),
        "expectExitCode": 0,
        "expectFile": display(file),
        "expectDigest": sha256_digest(content.as_bytes()),
    })
}

#[tokio::test(flavor = "multi_thread")]
async fn a_turn_writes_then_is_sealed_by_an_independent_verification() {
    let file = std::env::temp_dir().join(format!("pet-loop-e2e-{}.txt", std::process::id()));
    let _ = std::fs::remove_file(&file);
    let fixture = fixture(
        "happy",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({"path": display(&file), "content": "verified content"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("I wrote the file and verified its digest."),
        ]),
        true,
    );
    let request = fixture.request(
        "write the file",
        Some(verification_for(&file, "verified content")),
    );
    // The write lives outside the default workspace, so point the policy at it.
    let policy = PolicyConfig::for_workspace(&display(file.parent().expect("parent")), 1);
    let runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        pet_tools::registry(file.parent().expect("parent")),
        policy,
        Arc::new(ProcessVerifier::new()),
        fixture.runner.config().clone(),
    );
    let report = runner
        .run_turn(request.clone(), fixture.control(CancelToken::new()))
        .await
        .expect("turn runs");

    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.exit_code, 0);
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    assert_eq!(report.tool_executions, 1);
    assert_eq!(
        std::fs::read_to_string(&file).expect("file exists"),
        "verified content"
    );

    let categories = fixture.categories();
    let order: Vec<&Category> = categories.iter().collect();
    let position = |category: Category| {
        order
            .iter()
            .position(|candidate| **candidate == category)
            .unwrap_or_else(|| panic!("{category:?} missing from {categories:?}"))
    };
    assert!(position(Category::UserIntent) < position(Category::ToolCall));
    assert!(position(Category::ToolCall) < position(Category::OperationTransition));
    assert!(position(Category::ToolResult) < position(Category::VerificationEvidence));
    assert!(position(Category::VerificationEvidence) < position(Category::Delivery));
    assert!(position(Category::Delivery) < position(Category::TurnTerminal));

    // Every emitted envelope is published, and the barrier order is intact.
    let events = fixture.events();
    assert!(events
        .iter()
        .all(|event| event.watermark.stage == Stage::Published));
    let transitions: Vec<String> = events
        .iter()
        .filter(|event| event.category == Category::OperationTransition)
        .filter_map(|event| {
            event
                .payload
                .get("toState")
                .and_then(|state| state.as_str())
                .map(str::to_string)
        })
        .collect();
    assert_eq!(
        transitions,
        vec!["intent", "authorized", "started", "observed", "committed"],
        "the execute barrier must publish intent/authorized/started before the tool runs"
    );
    let terminal = events.last().expect("terminal");
    assert_eq!(terminal.category, Category::TurnTerminal);
    assert_eq!(terminal.payload["terminalState"], "completed");
    assert!(terminal.payload["verificationId"].is_string());

    let _ = std::fs::remove_file(&file);
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_cancel_during_a_tool_never_calls_the_model_again() {
    // **A handoff from inside the tool, not a barrier above it.** The `test.gate` probe writes
    // `armed` from its own body and then blocks until its endpoint answers; that line is the
    // fact this test needs, because "the tool is running" means `Tool::execute` was entered.
    //
    // The `authorized → started` transition used to be that fact, and is not any more: the
    // `Starting` and `BeforeExecute` points and the exec-point recheck now sit between the
    // execute barrier and the side effect, so a cancel raised on `started` can honestly land
    // before `execute` and be recorded as `not_started`. That outcome is real (nothing ran) and
    // is not the one this test is about, so raising the cancel there red the test on a race
    // between the gate chain and the cancel rather than on cancellation during a tool.
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
        .await
        .expect("loopback listener");
    let port = listener.local_addr().expect("local addr").port();
    let fixture = fixture(
        "cancel-tool",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "test.gate".to_string(),
                arguments: json!({"port": port}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("this must never be requested"),
        ]),
        true,
    );
    let request = fixture.request("hold the turn open", None);
    let cancel = CancelToken::new();
    let token = cancel.clone();
    let endpoint = tokio::spawn(async move {
        use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt};
        // A probe the turn never reaches fails here instead of leaving this test to hang: the
        // endpoint is what proves the tool's body ran, so its absence is the failure.
        let (mut stream, _) = tokio::time::timeout(Duration::from_secs(20), listener.accept())
            .await
            .expect("the turn reaches the gate's body")
            .expect("the gate dials its endpoint");
        let mut line = String::new();
        tokio::time::timeout(
            Duration::from_secs(20),
            tokio::io::BufReader::new(&mut stream).read_line(&mut line),
        )
        .await
        .expect("the gate announces itself")
        .expect("the armed line reads");
        assert_eq!(
            line.trim(),
            "armed",
            "the probe must announce itself from inside its body before this test cancels"
        );
        token.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
        // The gate drops its stream when it returns on the cancel. Only a gate that did not
        // return is released here, so a broken interrupt fails the assertions below instead of
        // holding the test until the probe's own 120 s deadline. The wait is long enough that
        // only a broken interrupt, never a slow machine, reaches the release.
        let mut release = [0u8; 1];
        match tokio::time::timeout(Duration::from_secs(10), stream.read(&mut release)).await {
            Ok(Ok(0)) => {}
            _ => {
                let _ = stream.write_all(b"go\n").await;
            }
        }
    });
    let started = std::time::Instant::now();
    let report = fixture
        .runner
        .run_turn(request, fixture.control(cancel))
        .await
        .expect("turn runs");
    endpoint.await.expect("the gate endpoint finishes");
    assert!(
        started.elapsed() < Duration::from_secs(3),
        "cancel must interrupt the tool"
    );
    assert_eq!(report.terminal_state, TerminalState::Cancelled);
    assert_eq!(report.exit_code, 4);
    assert_eq!(report.finalization_attempts, 0);
    assert_eq!(
        fixture.provider.call_count(),
        1,
        "exactly one model call happened, before the cancel"
    );
    assert_eq!(report.model_calls, 1);
    assert!(report.execution_quiescent);
    let terminal = report.terminal_event.payload.clone();
    assert_eq!(terminal["terminalState"], "cancelled");
    assert_eq!(terminal["quiescence"]["cancelRequested"], true);
    assert_eq!(terminal["finalizationAttempts"], 0);

    // The tool result is honest: it was interrupted and reaped, not "not started".
    let results: Vec<Value> = fixture
        .events()
        .iter()
        .filter(|event| event.category == Category::ToolResult)
        .map(|event| event.payload.clone())
        .collect();
    assert_eq!(results.len(), 1);
    assert_eq!(results[0]["outcome"], "cancelled_quiescent", "{results:?}");
    assert_eq!(results[0]["pairState"], "paired", "{results:?}");
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn cancelling_before_the_first_model_call_makes_zero_calls() {
    let fixture = fixture(
        "cancel-early",
        Script::new(vec![ScriptedTurn::text("never")]),
        false,
    );
    let request = fixture.request("do nothing", None);
    let cancel = CancelToken::new();
    cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
    let report = fixture
        .runner
        .run_turn(request, fixture.control(cancel))
        .await
        .expect("turn runs");
    assert_eq!(report.terminal_state, TerminalState::Cancelled);
    assert_eq!(report.model_calls, 0);
    assert_eq!(fixture.provider.call_count(), 0);
    let reasons: Vec<String> = report
        .reason_codes
        .iter()
        .map(|code| code.code.clone())
        .collect();
    assert!(
        reasons.contains(&"user_cancelled".to_string()),
        "{reasons:?}"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn reasoning_only_length_gets_three_bounded_continuations_then_fails_honestly() {
    let fixture = fixture(
        "reasoning-length",
        Script::new(vec![
            ScriptedTurn::reasoning_only_length("thinking hard"),
            ScriptedTurn::reasoning_only_length("still thinking"),
        ]),
        false,
    );
    let request = fixture.request("answer the question", None);
    let report = fixture
        .runner
        .run_turn(request, fixture.control(CancelToken::new()))
        .await
        .expect("turn runs");
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(
        report.finalization_attempts, 3,
        "three bounded no-tool continuations"
    );
    assert_eq!(report.finalization_records.len(), 3);
    let codes: Vec<String> = report
        .reason_codes
        .iter()
        .map(|code| code.code.clone())
        .collect();
    assert!(
        codes.contains(&"length_limit_exhausted".to_string()),
        "{codes:?}"
    );
    assert!(
        codes.contains(&"reasoning_only_no_text".to_string()),
        "{codes:?}"
    );
    assert_eq!(
        fixture.provider.call_count(),
        4,
        "one original + three bounded continuations"
    );
    fixture.cleanup();
}

/// The continuation also hits the limit: the turn fails, and the half answer it wrote is
/// still handed over.
///
/// `contracts/turn-lifecycle.md` §3.2 (降级仍失败时的诚实收口) does not allow this path to
/// collapse into "this round did nothing": the terminal stays `failed` with
/// `length_limit_exhausted`, the body that exists is delivered as a draft, and the item
/// that is still open says the draft stops in the middle and names the ways out.
///
/// Before this, the body was dropped on the floor: the store held the model messages, the
/// user read "this round did not work", and `pendingItems` was empty — a terminal claiming
/// there was nothing left to say about a turn that had produced words.
#[tokio::test(flavor = "multi_thread")]
async fn a_continuation_that_hits_the_limit_again_still_hands_over_the_half_answer() {
    let fixture = fixture(
        "length-cut-off",
        Script::new(vec![
            ScriptedTurn::length_with_text("the first half of the answer"),
            ScriptedTurn::length_with_text(" and the second half that also stopped"),
            ScriptedTurn::length_with_text(" and a third piece"),
            ScriptedTurn::length_with_text(" and a fourth piece"),
        ]),
        false,
    );
    let request = fixture.request("write and answer", None);
    let report = fixture
        .runner
        .run_turn(request, fixture.control(CancelToken::new()))
        .await
        .expect("turn runs");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(
        report.finalization_attempts, 3,
        "three bounded no-tool continuations"
    );
    assert_eq!(report.finalization_records.len(), 3);
    let codes: Vec<String> = report
        .reason_codes
        .iter()
        .map(|code| code.code.clone())
        .collect();
    assert!(
        codes.contains(&"length_limit_exhausted".to_string()),
        "{codes:?}"
    );

    // The body is delivered, labelled a draft, and every piece is concatenated in order.
    let deliveries: Vec<Value> = fixture
        .events()
        .into_iter()
        .filter(|event| event.category == Category::Delivery)
        .map(|event| event.payload)
        .collect();
    assert_eq!(
        deliveries.len(),
        1,
        "one delivery carrying the text that exists: {deliveries:#?}"
    );
    let delivery = &deliveries[0];
    assert_eq!(
        delivery["partial"],
        json!(true),
        "nothing verified it and it stops in the middle"
    );
    let digest = delivery["contentRef"]["digest"]
        .as_str()
        .expect("the delivery names the bytes it carries");
    let body = String::from_utf8(
        fixture
            .store
            .get_blob(digest)
            .expect("the delivered body reads back"),
    )
    .expect("the body is text");
    assert_eq!(
        body,
        "the first half of the answer and the second half that also stopped and a third piece and a fourth piece",
        "the draft is the whole body that exists, every piece in the order it came"
    );
    let pending: Vec<&str> = delivery["pendingItems"]
        .as_array()
        .expect("pending items")
        .iter()
        .filter_map(|item| item.as_str())
        .collect();
    assert_eq!(pending.len(), 1, "{pending:?}");
    assert!(
        pending[0].contains("cut off") && pending[0].contains("output limit"),
        "the item says what is missing from the draft: {}",
        pending[0]
    );
    assert!(
        pending[0].contains("Raise the output budget"),
        "and how to get a whole one: {}",
        pending[0]
    );

    // The terminal names the same open item, and it is not empty.
    let terminal = fixture
        .events()
        .into_iter()
        .find(|event| event.category == Category::TurnTerminal)
        .expect("a terminal")
        .payload;
    assert_eq!(
        terminal["pendingItems"], delivery["pendingItems"],
        "the terminal and the delivery name the same unresolved item"
    );

    fixture.cleanup();
}

/// No body at all is the other half of the same rule: nothing to hand over, and the one
/// item that states exactly that — not a silent empty delivery, and not an empty
/// `pendingItems` list that reads as "nothing left to say".
#[tokio::test(flavor = "multi_thread")]
async fn a_cut_off_with_no_body_says_so_instead_of_delivering_nothing() {
    let fixture = fixture(
        "length-no-body",
        Script::new(vec![
            ScriptedTurn::length_with_text("   "),
            ScriptedTurn::length_with_text(""),
        ]),
        false,
    );
    let request = fixture.request("answer", None);
    let report = fixture
        .runner
        .run_turn(request, fixture.control(CancelToken::new()))
        .await
        .expect("turn runs");
    assert_eq!(report.terminal_state, TerminalState::Failed);

    let deliveries = fixture
        .events()
        .into_iter()
        .filter(|event| event.category == Category::Delivery)
        .count();
    assert_eq!(
        deliveries, 0,
        "a delivery with no words in it is not something a reader can use"
    );
    let terminal = fixture
        .events()
        .into_iter()
        .find(|event| event.category == Category::TurnTerminal)
        .expect("a terminal")
        .payload;
    let pending: Vec<&str> = terminal["pendingItems"]
        .as_array()
        .expect("pending items")
        .iter()
        .filter_map(|item| item.as_str())
        .collect();
    assert_eq!(pending.len(), 1, "{pending:?}");
    assert!(
        pending[0].contains("no answer text was produced"),
        "the item states the absence rather than leaving the list empty: {}",
        pending[0]
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_length_truncated_answer_recovers_through_one_continuation() {
    let file = std::env::temp_dir().join(format!("pet-loop-cont-{}.txt", std::process::id()));
    let _ = std::fs::remove_file(&file);
    let fixture = fixture(
        "length-continue",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({"path": display(&file), "content": "alpha"}),
                delay_ms: None,
            }]),
            ScriptedTurn::length_with_text("partial answer "),
            ScriptedTurn::text("complete answer"),
        ]),
        true,
    );
    let request = fixture.request("write and answer", Some(verification_for(&file, "alpha")));
    let policy = PolicyConfig::for_workspace(&display(file.parent().expect("parent")), 1);
    let runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        pet_tools::registry(file.parent().expect("parent")),
        policy,
        Arc::new(ProcessVerifier::new()),
        fixture.runner.config().clone(),
    );
    let report = runner
        .run_turn(request, fixture.control(CancelToken::new()))
        .await
        .expect("turn runs");
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.finalization_attempts, 1);
    assert!(
        report.answer.contains("complete answer"),
        "{}",
        report.answer
    );
    let _ = std::fs::remove_file(&file);
    fixture.cleanup();
}

/// A length continuation is bounded by the same request/idle policy as a round: a slow
/// continuation past the old 15 s finalization cap still completes, and the finalization
/// record states its real elapsed time and policy deadline.
#[tokio::test(start_paused = true)]
async fn a_length_continuation_past_the_old_15_second_cap_is_not_cut() {
    let fixture = fixture(
        "length-slow-continuation",
        Script::new(vec![
            ScriptedTurn::length_with_text("slow "),
            ScriptedTurn {
                delay_ms: Some(20_000),
                ..ScriptedTurn::text("continuation")
            },
        ]),
        false,
    );
    let request = fixture.request("write slowly", None);
    let report = fixture
        .runner
        .run_turn(request, fixture.control(CancelToken::new()))
        .await
        .expect("turn runs");
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "slow continuation");
    assert_eq!(report.finalization_attempts, 1);
    assert_eq!(report.finalization_records.len(), 1);
    let record = report
        .finalization_records
        .first()
        .expect("the record exists");
    let bytes = fixture
        .store
        .get_blob(&record.digest)
        .expect("finalization record blob");
    let record: Value = serde_json::from_slice(&bytes).expect("record JSON");
    assert_eq!(
        record["finalization"]["bounded"]["deadlineMs"],
        json!(0),
        "default policy has no fixed absolute request deadline: {record}"
    );
    fixture.cleanup();
}

/// Three no-tool continuations may complete a long answer, and the delivered body is
/// every piece concatenated once in order — no piece lost, none duplicated.
#[tokio::test(flavor = "multi_thread")]
async fn three_length_continuations_concatenate_every_piece_once() {
    let fixture = fixture(
        "length-three-continuations",
        Script::new(vec![
            ScriptedTurn::length_with_text("alpha"),
            ScriptedTurn::length_with_text("-beta"),
            ScriptedTurn::length_with_text("-gamma"),
            ScriptedTurn::text("-delta"),
        ]),
        false,
    );
    let request = fixture.request("write a long answer", None);
    let report = fixture
        .runner
        .run_turn(request, fixture.control(CancelToken::new()))
        .await
        .expect("turn runs");
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "alpha-beta-gamma-delta");
    assert_eq!(report.finalization_attempts, 3);
    assert_eq!(report.finalization_records.len(), 3);
    assert_eq!(
        fixture.provider.call_count(),
        4,
        "the length round plus three continuations"
    );
    fixture.cleanup();
}

/// The request ceiling is a budget, so running out of it is a *failure* terminal with
/// its own code — not a silent stop that a caller could mistake for an answer.
///
/// The token ceiling alone never bounded this: the end-to-end document run used 11
/// requests and 217 000 prompt tokens on a small template, so the only thing that
/// stopped it was a budget three times the size of the task.
#[tokio::test(flavor = "multi_thread")]
async fn a_turn_that_runs_out_of_requests_fails_explicitly() {
    let script = Script::new(
        (0..10)
            .map(|_| {
                ScriptedTurn::tool_use(vec![ScriptedToolCall {
                    name: "test.sleep".to_string(),
                    arguments: json!({"ms": 1}),
                    delay_ms: None,
                }])
            })
            .collect(),
    );
    let fixture = fixture("request-cap", script, false);
    let mut config = fixture.runner.config().clone();
    config.budget.max_model_requests = Some(3);
    // A tight loop never returns `Pending`, so an outer `tokio::time::timeout` cannot
    // fire inside it; the wall-clock ceiling is the only backstop that makes this test
    // terminate when the request ceiling is removed (which is exactly what the ablation
    // does). It is a termination backstop, not the subject: three cheap calls plus the
    // delivery request take milliseconds on an idle machine but can pass two seconds when
    // every other test in this binary is running, so it is stated wide enough to stay out
    // of the way.
    config.budget.max_wall_clock_ms = 10_000;
    config.wall_clock_explicit = true;
    let policy = PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
        .journal_root(&display(&fixture.root.join("store")));
    let runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        // The script below calls `test.sleep`: a cheap tool call, many times over.
        pet_tools::test_registry(&fixture.workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        config,
    );
    let report = runner
        .run_turn(
            fixture.request("keep looking", None),
            fixture.control(CancelToken::new()),
        )
        .await
        .expect("the turn ends, it does not hang");
    assert_eq!(
        report.terminal_state,
        TerminalState::BudgetExhausted,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.exit_code, 3, "a bounded turn is not a success");
    assert_eq!(
        report.model_calls, 4,
        "three work requests up to the ceiling, plus the one delivery request the same \
         budget allows past it (D4.5-A4) — the ceiling still decides, it just does not \
         leave the user with nothing to read"
    );
    let last = fixture
        .provider
        .last_request()
        .expect("the wrap-up request was made");
    assert!(
        last.tools.is_empty(),
        "the request past the ceiling may not do work: it may only ask for the answer"
    );
    let codes: Vec<String> = report
        .reason_codes
        .iter()
        .map(|code| code.code.clone())
        .collect();
    assert!(
        codes.contains(&"budget_user_limit".to_string()),
        "the failure must name the budget that ran out: {codes:?}"
    );
    let detail = report.reason_codes[0].detail.clone().unwrap_or_default();
    assert!(
        detail.contains("3 model requests") && detail.contains("3 request budget"),
        "the detail must report both numbers: {detail:?}"
    );
    fixture.cleanup();
}

/// The same ceiling must not touch a task that fits: three requests granted, two used,
/// and the turn completes through verification as usual.
#[tokio::test(flavor = "multi_thread")]
async fn a_task_that_fits_the_request_budget_is_unaffected() {
    let file =
        std::env::temp_dir().join(format!("pet-loop-request-fit-{}.txt", std::process::id()));
    let _ = std::fs::remove_file(&file);
    let fixture = fixture(
        "request-fit",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({"path": display(&file), "content": "fits"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("written"),
        ]),
        true,
    );
    let policy = PolicyConfig::for_workspace(&display(file.parent().expect("parent")), 1);
    let mut config = fixture.runner.config().clone();
    config.budget.max_model_requests = Some(3);
    let runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        pet_tools::registry(file.parent().expect("parent")),
        policy,
        Arc::new(ProcessVerifier::new()),
        config,
    );
    let report = runner
        .run_turn(
            fixture.request("write the file", Some(verification_for(&file, "fits"))),
            fixture.control(CancelToken::new()),
        )
        .await
        .expect("turn runs");
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.model_calls, 2, "{report:?}");
    let _ = std::fs::remove_file(&file);
    fixture.cleanup();
}

/// **Policy change (W30-N07).** The terminal moved to the fifth state: the code left
/// `verification_failed` in D4.5-A8 (nothing judged this turn, so it is unjudged rather
/// than failed) and now says *what did happen* — the answer was delivered and nothing
/// declared a criterion to judge it. The claim this test makes — no spec, no completion —
/// is unchanged.
#[tokio::test(flavor = "multi_thread")]
async fn without_a_verification_spec_the_turn_cannot_claim_completion() {
    let fixture = fixture(
        "no-verification",
        Script::new(vec![ScriptedTurn::text("I believe I am done.")]),
        false,
    );
    let request = fixture.request("say you are done", None);
    let report = fixture
        .runner
        .run_turn(request, fixture.control(CancelToken::new()))
        .await
        .expect("turn runs");
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    let codes: Vec<String> = report
        .reason_codes
        .iter()
        .map(|code| code.code.clone())
        .collect();
    assert_eq!(
        codes,
        vec!["delivered_without_criteria".to_string()],
        "the fifth state admits exactly one code"
    );
    assert_eq!(
        report.exit_code, 5,
        "delivered-but-unverified is not the failure exit code"
    );
    assert_eq!(report.verification_id, None);
    assert_eq!(report.verification_verdict, None);
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_failed_verification_keeps_the_answer_as_an_explicit_draft() {
    let file = std::env::temp_dir().join(format!("pet-loop-fail-{}.txt", std::process::id()));
    let _ = std::fs::remove_file(&file);
    let fixture = fixture(
        "verification-fails",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({"path": display(&file), "content": "actual"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("done"),
        ]),
        true,
    );
    // The expectation names different content, so the verifier must fail it.
    let request = fixture.request(
        "write the file",
        Some(verification_for(&file, "expected-but-not-written")),
    );
    let policy = PolicyConfig::for_workspace(&display(file.parent().expect("parent")), 1);
    let runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        pet_tools::registry(file.parent().expect("parent")),
        policy,
        Arc::new(ProcessVerifier::new()),
        fixture.runner.config().clone(),
    );
    let report = runner
        .run_turn(request, fixture.control(CancelToken::new()))
        .await
        .expect("turn runs");
    assert_eq!(report.terminal_state, TerminalState::Failed);
    let delivery = fixture
        .events()
        .into_iter()
        .find(|event| event.category == Category::Delivery)
        .expect("delivery event");
    assert_eq!(delivery.payload["partial"], true);
    assert!(delivery.payload["verificationId"].is_null());
    let _ = std::fs::remove_file(&file);
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_twelve_round_turn_completes_because_there_is_no_round_limit() {
    let readme = std::env::temp_dir().join(format!("pet-loop-rounds-{}.txt", std::process::id()));
    std::fs::write(&readme, "content").expect("seed");
    // Twelve reads of twelve **different** files: twelve units of new evidence, which is
    // what `contracts/budget.md` §3 calls effective progress and what fixture
    // `S-TEN-ROUNDS-NOT-A-LIMIT` pins. Twelve reads of the *same* file would be the same
    // tool+arguments+result triple repeated — a turn going in circles, which the shape
    // ceiling in `pet-loop/src/progress.rs` is there to stop — so it could not test the
    // absence of a round limit at all.
    let mut turns = Vec::new();
    let mut files = Vec::new();
    for index in 0..12 {
        let file = std::env::temp_dir().join(format!(
            "pet-loop-rounds-{}-{index}.txt",
            std::process::id()
        ));
        std::fs::write(&file, format!("content {index}")).expect("seed");
        files.push(file.clone());
        turns.push(ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.read".to_string(),
            arguments: json!({"path": display(&file)}),
            delay_ms: None,
        }]));
    }
    turns.push(ScriptedTurn::text("read twelve different files"));
    let fixture = fixture("rounds", Script::new(turns), false);
    let request = fixture.request(
        "read a file a round",
        Some(verification_for(&readme, "content")),
    );
    let policy = PolicyConfig::for_workspace(&display(readme.parent().expect("parent")), 1);
    let runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        pet_tools::registry(readme.parent().expect("parent")),
        policy,
        Arc::new(ProcessVerifier::new()),
        fixture.runner.config().clone(),
    );
    let report = runner
        .run_turn(request, fixture.control(CancelToken::new()))
        .await
        .expect("turn runs");
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert!(
        report.rounds >= 13,
        "rounds are diagnostic, got {}",
        report.rounds
    );
    assert_eq!(report.tool_executions, 12);
    let _ = std::fs::remove_file(&readme);
    for file in files {
        let _ = std::fs::remove_file(&file);
    }
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_token_budget_stops_the_turn_with_a_namespaced_reason() {
    let fixture = fixture(
        "budget",
        Script::new(vec![ScriptedTurn {
            input_tokens: Some(10_000),
            output_tokens: Some(10_000),
            ..ScriptedTurn::text("expensive")
        }]),
        false,
    );
    let mut config = fixture.runner.config().clone();
    config.budget.max_tokens = Some(100);
    let runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        pet_tools::registry(&fixture.workspace),
        PolicyConfig::for_workspace(&display(&fixture.workspace), 1),
        Arc::new(ProcessVerifier::new()),
        config,
    );
    let request = fixture.request("spend too much", None);
    let report = runner
        .run_turn(request, fixture.control(CancelToken::new()))
        .await
        .expect("turn runs");
    assert_eq!(report.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(report.exit_code, 3);
    assert_eq!(report.reason_codes[0].code, "budget_tokens");
    fixture.cleanup();
}

/// Rebuilds the fixture's runner with an explicit whole-turn token budget.
fn with_token_budget(fixture: &mut Fixture, tokens: Option<u64>) {
    let mut config = fixture.runner.config().clone();
    config.budget.max_tokens = tokens;
    fixture.runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        pet_tools::registry(&fixture.workspace),
        PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
            .journal_root(&display(&fixture.root.join("store"))),
        Arc::new(ProcessVerifier::new()),
        config,
    );
}

/// A scripted turn that reports 40 000 tokens across its one request.
fn expensive_script() -> Script {
    Script::new(vec![ScriptedTurn {
        input_tokens: Some(20_000),
        output_tokens: Some(20_000),
        ..ScriptedTurn::text("expensive")
    }])
}

/// There is no implicit whole-turn token gate derived from the model's window or the
/// request ceiling: a 40 000-token turn on a 32k model runs when no token budget is
/// stated, even with an explicit request ceiling. Only an explicit token budget gates it.
#[tokio::test(flavor = "multi_thread")]
async fn the_turn_token_gate_is_explicit_not_derived() {
    let roomy = fixture(
        "budget-turn-own-32k",
        expensive_script().with_limits(declared(32_768, 4_096)),
        false,
    );
    let (report, _) = run_and_capture(&roomy, "spend").await;
    assert_ne!(
        report.terminal_state,
        TerminalState::BudgetExhausted,
        "40 000 tokens with no stated token ceiling: {:?}",
        report.reason_codes
    );
    assert!(
        !report
            .reason_codes
            .iter()
            .any(|reason| reason.code == "budget_tokens"),
        "{:?}",
        report.reason_codes
    );
    roomy.cleanup();

    // An explicit request ceiling no longer implies a token ceiling of N × the window.
    let tight = fixture(
        "budget-turn-own-one-request",
        expensive_script().with_limits(declared(32_768, 4_096)),
        false,
    );
    let mut config = tight.runner.config().clone();
    config.budget.max_model_requests = Some(1);
    let runner = TurnRunner::new(
        tight.store.clone(),
        tight.provider.clone(),
        pet_tools::registry(&tight.workspace),
        PolicyConfig::for_workspace(&display(&tight.workspace), 1)
            .journal_root(&display(&tight.root.join("store"))),
        Arc::new(ProcessVerifier::new()),
        config,
    );
    let report = runner
        .run_turn(
            tight.request("spend too much", None),
            tight.control(CancelToken::new()),
        )
        .await
        .expect("the turn runs");
    assert!(
        !report
            .reason_codes
            .iter()
            .any(|reason| reason.code == "budget_tokens"),
        "one allowed request must not imply a one-window token ceiling: {:?}",
        report.reason_codes
    );
    tight.cleanup();

    // An explicit token ceiling is still a real gate, with its number in the detail.
    let mut explicit = fixture(
        "budget-turn-explicit",
        expensive_script().with_limits(declared(32_768, 4_096)),
        false,
    );
    with_token_budget(&mut explicit, Some(32_768));
    let (report, _) = run_and_capture(&explicit, "spend").await;
    assert_eq!(report.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(report.reason_codes[0].code, "budget_tokens");
    let detail = report.reason_codes[0].detail.clone().unwrap_or_default();
    assert!(
        detail.contains("32768"),
        "the trigger must state the gate the turn ran against, got {detail:?}"
    );
    explicit.cleanup();
}

/// An explicit budget is not clamped to the model's window: a caller may narrow a wide
/// model, and may also run a small model past its own window because the gate counts
/// cumulative spend, not one context.
#[tokio::test(flavor = "multi_thread")]
async fn an_explicit_budget_is_not_clamped_to_the_window() {
    let mut narrowed = fixture(
        "budget-override-narrow",
        expensive_script().with_limits(declared(128_000, 16_384)),
        false,
    );
    with_token_budget(&mut narrowed, Some(1_000));
    let (report, _) = run_and_capture(&narrowed, "spend").await;
    assert_eq!(report.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(report.reason_codes[0].code, "budget_tokens");
    narrowed.cleanup();

    let mut widened = fixture(
        "budget-override-wide",
        expensive_script().with_limits(declared(32_768, 4_096)),
        false,
    );
    with_token_budget(&mut widened, Some(100_000));
    let (report, _) = run_and_capture(&widened, "spend").await;
    assert_ne!(
        report.terminal_state,
        TerminalState::BudgetExhausted,
        "an explicit 100 000 token budget is not clamped back to the 32k window: {:?}",
        report.reason_codes
    );
    widened.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_late_result_enters_the_audit_trail_without_advancing_the_turn() {
    let fixture = fixture(
        "late",
        Script::new(vec![ScriptedTurn::text("nothing to do")]),
        false,
    );
    let request = fixture.request("finish quickly", None);
    let report = fixture
        .runner
        .run_turn(request, fixture.control(CancelToken::new()))
        .await
        .expect("turn runs");
    // A plain answer with no criterion: the fifth state, and the precondition this test
    // needs — a turn that is closed and terminal before the late result arrives.
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);

    let late = fixture
        .runner
        .record_late_result(
            &fixture.identity,
            "operation:late-1",
            Outcome::OutcomeUnknown,
            "the effect was observed after the turn ended",
        )
        .expect("late result recorded");
    assert_eq!(late.category, Category::ToolResult);
    assert_eq!(late.payload["lateNotice"], true);
    assert_eq!(late.payload["pairState"], "audit_only");
    assert_eq!(late.payload["outcome"], "outcome_unknown");

    let terminal_after = fixture
        .store
        .turn("turn:t1")
        .expect("turn row")
        .expect("turn exists");
    assert_eq!(
        terminal_after.terminal_state.as_deref(),
        Some("delivered_unverified")
    );

    // A late result for a turn that never ended is refused: it has nowhere to be
    // audited, and pretending otherwise would advance a live turn.
    let live_identity = fixture.identity.clone().with_turn("turn:not-started");
    let error = fixture
        .runner
        .record_late_result(
            &live_identity,
            "operation:late-2",
            Outcome::Succeeded,
            "should be refused",
        )
        .expect_err("must refuse");
    assert!(format!("{error}").contains("not terminal"), "{error}");
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn plan_updates_persist_server_derived_revisions_and_diffs() {
    let fixture = fixture(
        "plan-revision",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "plan.update".into(),
                arguments: json!({"items":[{"id":"a","text":"step","status":"pending"}]}),
                delay_ms: None,
            }]),
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "plan.update".into(),
                arguments: json!({"items":[{"id":"a","text":"renamed","status":"pending"},{"id":"b","text":"extra","status":"pending"}]}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("plan recorded"),
        ]),
        true,
    );
    let request = fixture.request("plan this work", None);
    fixture
        .runner
        .run_turn(request, fixture.control(CancelToken::new()))
        .await
        .expect("turn");
    let events = fixture.events();
    let revisions: Vec<_> = events
        .iter()
        .filter(|event| event.category == Category::PlanRevision)
        .collect();
    assert_eq!(
        revisions.len(),
        2,
        "revision payloads={:?}",
        revisions
            .iter()
            .map(|event| &event.payload)
            .collect::<Vec<_>>()
    );
    assert_eq!(revisions[0].payload["revision"], 1);
    assert_eq!(revisions[0].payload["baseRevision"], 0);
    assert_eq!(revisions[0].payload["changed"], true);
    let results: Vec<_> = events
        .iter()
        .filter(|event| event.category == Category::ToolResult)
        .collect();
    let calls: Vec<_> = events
        .iter()
        .filter(|event| event.category == Category::ToolCall)
        .collect();
    assert_eq!(
        results
            .iter()
            .map(|event| event.identity.operation_id.as_deref())
            .collect::<Vec<_>>(),
        calls
            .iter()
            .map(|event| event.payload["operationId"].as_str())
            .collect::<Vec<_>>()
    );
    assert_eq!(
        revisions[1].payload["revision"],
        2,
        "revisions={:?}",
        revisions
            .iter()
            .map(|event| event.payload.clone())
            .collect::<Vec<_>>()
    );
    assert_eq!(revisions[1].payload["baseRevision"], 1);
    assert_eq!(revisions[1].payload["replacedIds"], json!(["a"]));
    assert!(revisions[1].payload["removedIds"]
        .as_array()
        .unwrap()
        .is_empty());
    let latest_result = events
        .iter()
        .rfind(|event| {
            event.category == Category::ToolResult && event.payload.get("planRevision").is_some()
        })
        .expect("durable result carries revision");
    let output_digest = latest_result
        .payload
        .pointer("/outputRef/digest")
        .and_then(Value::as_str)
        .expect("snapshot blob");
    let snapshot = String::from_utf8(
        fixture
            .store
            .get_blob(output_digest)
            .expect("read durable snapshot"),
    )
    .expect("UTF-8");
    let parsed = pet_tools::Plan::parse(&snapshot).expect("latest snapshot parses after readback");
    assert_eq!(parsed.revision(), 2);
    fixture.cleanup();
}

/// The plan is carried as one live block, not as prose the next turn may paraphrase: the
/// block lands with the revision that produced it, a repeated plan does not rewrite it, a
/// changed plan replaces it, and clearing the plan retires it.
///
/// The assertions read the log's block records and the requests the provider was really
/// handed: a byte-stable system head with no live context, and the plan as a trailing
/// `Role::User` background message.
#[tokio::test(flavor = "multi_thread")]
async fn a_plan_is_one_live_block_and_is_retired_when_cleared() {
    let plan = |items: Value| {
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "plan.update".into(),
            arguments: json!({"items": items}),
            delay_ms: None,
        }])
    };
    let fixture = fixture(
        "plan-live-block",
        Script::new(vec![
            plan(json!([{"id":"a","text":"read the log","status":"pending"}])),
            // the same plan again: saying it twice is not a new fact
            plan(json!([{"id":"a","text":"read the log","status":"pending"}])),
            plan(json!([
                {"id":"a","text":"read the log","status":"completed"},
                {"id":"b","text":"write the report","status":"in_progress"},
            ])),
            plan(json!([])),
            ScriptedTurn::text("recorded"),
        ]),
        true,
    );
    let request = fixture.request("keep the plan", None);
    fixture
        .runner
        .run_turn(request, fixture.control(CancelToken::new()))
        .await
        .expect("turn");

    let blocks: Vec<_> = fixture
        .events()
        .iter()
        .filter_map(pet_context::LiveContextBlock::from_event)
        .filter(|block| block.key == pet_context::LIVE_KEY_PLAN)
        .collect();
    assert_eq!(
        blocks.len(),
        3,
        "one block per distinct plan, not one per call: {:?}",
        blocks.iter().map(|block| &block.value).collect::<Vec<_>>()
    );
    assert!(
        !blocks[0].retired && blocks[0].value.contains("1. [pending] read the log"),
        "the first block states the plan the server derived: {:?}",
        blocks[0]
    );
    assert!(
        !blocks[1].retired
            && blocks[1]
                .value
                .contains("2. [in_progress] write the report"),
        "a changed plan replaces the block: {:?}",
        blocks[1]
    );
    assert_eq!(
        blocks[1].revision,
        blocks[0].revision + 1,
        "the replacement is the next version of the key"
    );
    assert!(
        blocks[2].retired,
        "a cleared plan is retired instead of left standing: {:?}",
        blocks[2]
    );

    let requests = fixture.provider.requests();
    assert_eq!(requests.len(), 5, "one request per scripted round");
    let system_head = |index: usize| requests[index].messages[0].text.as_str();
    for (round, pair) in requests.windows(2).enumerate() {
        let before = &pair[0].messages;
        let after = &pair[1].messages;
        assert!(after.starts_with(before), "tail break after round {round}");
        let appended = &after[before.len()..];
        assert_eq!(appended[0].role, Role::Assistant);
        assert_eq!(appended[1].role, Role::Tool);
        assert_eq!(appended.len(), if round == 1 { 2 } else { 3 });
    }
    let live_tail = |index: usize| {
        requests[index]
            .messages
            .iter()
            .rfind(|message| {
                message.role == Role::User
                    && message.text.starts_with(pet_context::LIVE_BACKGROUND_NOTE)
            })
            .map(|message| message.text.as_str())
    };
    for (index, request) in requests.iter().enumerate() {
        assert_eq!(request.messages[0].role, Role::System);
        assert_eq!(
            request.messages[0].text,
            system_head(0),
            "the cached system head stays byte-for-byte stable on request {index}"
        );
        assert!(
            !request.messages[0]
                .text
                .contains(pet_context::LIVE_BLOCK_MARKER)
                && !request.messages[0].text.contains("read the log")
                && !request.messages[0].text.contains("write the report"),
            "no live context enters the system head: {}",
            request.messages[0].text
        );
    }
    assert!(
        live_tail(0).is_none_or(|text| !text.contains("plan.current")),
        "no plan block before the first update; the original goal may still be live"
    );
    let updated = live_tail(1).expect("the update lands as a trailing user background message");
    assert!(
        updated.contains(pet_context::LIVE_BLOCK_MARKER)
            && updated.contains("1. [pending] read the log"),
        "the request after the update re-states the plan verbatim: {updated}"
    );
    assert_eq!(
        live_tail(2),
        Some(updated),
        "a repeated plan must not rewrite the trailing background bytes"
    );
    let replaced = live_tail(3).expect("the replacement block reaches the next request");
    assert!(
        replaced.contains("2. [in_progress] write the report")
            && !replaced.contains("1. [pending] read the log"),
        "the next request carries the newest plan and only it: {replaced}"
    );
    let retired = live_tail(4).expect("retirement must supersede the historical plan");
    assert!(retired.contains("plan.current") && retired.contains("retired"));
    assert!(!retired.contains("write the report"));
    fixture.cleanup();
}

/// A plan written on a branch forked after its parent reached revision 2 continues the
/// inherited revision, supersedes the parent's live block instead of being hidden by it, and
/// clearing it retires the block on the child's lineage while the parent keeps its plan.
#[tokio::test(flavor = "multi_thread")]
async fn a_forked_plan_update_and_clear_read_lineage_revision_and_retire() {
    let plan = |items: Value| {
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "plan.update".into(),
            arguments: json!({"items": items}),
            delay_ms: None,
        }])
    };
    let fixture = fixture(
        "plan-live-block-fork",
        Script::new(vec![
            plan(json!([{"id":"a","text":"parent plan one","status":"pending"}])),
            plan(json!([
                {"id":"a","text":"parent plan one","status":"completed"},
                {"id":"b","text":"parent plan two","status":"pending"},
            ])),
            ScriptedTurn::text("parent planned"),
            ScriptedTurn::text("anchor reply"),
            plan(json!([{"id":"c","text":"child plan","status":"pending"}])),
            ScriptedTurn::text("child planned"),
            plan(json!([])),
            ScriptedTurn::text("child cleared"),
        ]),
        true,
    );
    let parent = fixture.identity.clone().with_turn("turn:parent");
    fixture
        .runner
        .run_turn(
            fixture.request_on(&parent, "parent-plan", "plan the work"),
            fixture.control(CancelToken::new()),
        )
        .await
        .expect("parent plan turn");
    let anchor_identity = fixture.identity.clone().with_turn("turn:anchor");
    fixture
        .runner
        .run_turn(
            fixture.request_on(&anchor_identity, "anchor", "later message"),
            fixture.control(CancelToken::new()),
        )
        .await
        .expect("anchor turn");

    let anchor = fixture
        .events()
        .into_iter()
        .find(|event| {
            event.category == Category::UserIntent
                && event.identity.turn_id.as_deref() == Some("turn:anchor")
        })
        .expect("parent anchor message");
    fixture
        .store
        .record_branch_fork(pet_store::BranchForkRequest::recall(
            &anchor_identity,
            "event:fork-plan-child",
            "branch:c1",
            "turn:anchor",
            &anchor.event_id,
        ))
        .expect("fork");

    let child = Identity {
        branch_id: "branch:c1".into(),
        ..fixture.identity.clone()
    }
    .with_turn("turn:child");
    fixture
        .runner
        .run_turn(
            fixture.request_on(&child, "child-plan", "update the plan"),
            fixture.control(CancelToken::new()),
        )
        .await
        .expect("child update turn");

    let history = fixture
        .store
        .canonical_history("session:s1", "branch:c1", 0)
        .expect("child history");
    let blocks: Vec<_> = history
        .events
        .iter()
        .filter_map(pet_context::LiveContextBlock::from_event)
        .filter(|block| block.key == pet_context::LIVE_KEY_PLAN)
        .collect();
    assert_eq!(
        blocks.len(),
        3,
        "the parent's two versions and the child's update: {:?}",
        blocks
            .iter()
            .map(|block| (&block.value, block.revision, block.retired))
            .collect::<Vec<_>>()
    );
    assert_eq!(blocks[1].revision, 2, "the inherited newest version");
    assert_eq!(
        blocks[2].revision, 3,
        "the child's block bumps past the inherited revision 2"
    );
    assert!(
        !blocks[2].retired && blocks[2].value.contains("child plan"),
        "the child's plan supersedes the parent's: {:?}",
        blocks[2]
    );
    let active = pet_context::LiveBlocks::from_events(&history.events);
    assert_eq!(
        active
            .get(pet_context::LIVE_KEY_PLAN)
            .map(|block| (block.revision, block.value.contains("child plan"))),
        Some((3, true)),
        "the request on the child renders the child's plan"
    );
    let revisions: Vec<_> = history
        .events
        .iter()
        .filter(|event| event.category == Category::PlanRevision)
        .collect();
    let latest = revisions.last().expect("child plan revision");
    assert_eq!(latest.payload["revision"], 3);
    assert_eq!(latest.payload["baseRevision"], 2);

    let child_clear = Identity {
        branch_id: "branch:c1".into(),
        ..fixture.identity.clone()
    }
    .with_turn("turn:child-clear");
    fixture
        .runner
        .run_turn(
            fixture.request_on(&child_clear, "child-clear", "clear the plan"),
            fixture.control(CancelToken::new()),
        )
        .await
        .expect("child clear turn");

    let cleared = fixture
        .store
        .canonical_history("session:s1", "branch:c1", 0)
        .expect("child history after clear");
    let cleared_blocks: Vec<_> = cleared
        .events
        .iter()
        .filter_map(pet_context::LiveContextBlock::from_event)
        .filter(|block| block.key == pet_context::LIVE_KEY_PLAN)
        .collect();
    assert_eq!(
        cleared_blocks.len(),
        4,
        "the cleared plan adds a retirement record: {:?}",
        cleared_blocks
            .iter()
            .map(|block| (&block.value, block.revision, block.retired))
            .collect::<Vec<_>>()
    );
    let retired = cleared_blocks.last().expect("retirement record");
    assert!(retired.retired, "clearing the plan retires it");
    assert_eq!(
        retired.revision, 4,
        "the retirement is the next version past the child's block"
    );
    let cleared_active = pet_context::LiveBlocks::from_events(&cleared.events);
    assert!(
        cleared_active
            .get(pet_context::LIVE_KEY_PLAN)
            .is_some_and(|block| block.retired),
        "the child renders no plan after clearing it"
    );
    let cleared_revisions: Vec<_> = cleared
        .events
        .iter()
        .filter(|event| event.category == Category::PlanRevision)
        .collect();
    let latest_clear = cleared_revisions.last().expect("clear plan revision");
    assert_eq!(latest_clear.payload["revision"], 4);
    assert_eq!(latest_clear.payload["baseRevision"], 3);

    let parent_plan: Vec<_> = fixture
        .events()
        .into_iter()
        .filter_map(|event| pet_context::LiveContextBlock::from_event(&event))
        .filter(|block| block.key == pet_context::LIVE_KEY_PLAN)
        .collect();
    assert_eq!(
        parent_plan.len(),
        2,
        "the parent branch holds only its own plan records"
    );
    let parent_latest = parent_plan.last().expect("parent plan");
    assert!(!parent_latest.retired);
    assert_eq!(parent_latest.revision, 2);
    assert!(parent_latest.value.contains("parent plan two"));
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn steering_is_recorded_as_its_own_user_intent() {
    let fixture = fixture(
        "steering",
        Script::new(vec![ScriptedTurn::text("acknowledged")]),
        false,
    );
    let steering = Arc::new(SharedSteering::new());
    let payload = json!({"text": "steer me"});
    let dedup = DedupKey::from_identity(&fixture.identity, "submission:steer1");
    let receipt = match fixture
        .store
        .accept_submission(&dedup, &payload, "receipt:steer1", None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("conflict"),
    };
    steering.push(SteeringInput {
        submission_id: "submission:steer1".to_string(),
        steering_receipt: pet_loop::SteeringReceipt {
            submission_id: "submission:steer1".to_string(),
            accepted_at: receipt.accepted_at.clone(),
            target_turn_id: None,
            status: pet_loop::SteeringStatus::Accepted,
            reason: None,
        },
        receipt,
        text: "steer me".to_string(),
    });
    let request = fixture.request("initial task", None);
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: steering.clone(),
    };
    fixture
        .runner
        .run_turn(request, control)
        .await
        .expect("turn runs");
    let intents: Vec<Value> = fixture
        .events()
        .into_iter()
        .filter(|event| event.category == Category::UserIntent)
        .map(|event| event.payload)
        .collect();
    assert!(
        intents
            .iter()
            .any(|payload| payload["intentKind"] == "steering"),
        "{intents:?}"
    );
    let admission = fixture
        .store
        .admission(&DedupKey::from_identity(
            &fixture.identity,
            "submission:steer1",
        ))
        .expect("admission")
        .expect("row");
    assert!(admission.is_admitted());
    let all_events = fixture.events();
    let receipt_events: Vec<_> = all_events
        .iter()
        .filter(|event| event.category == Category::SteeringReceipt)
        .collect();
    assert_eq!(
        receipt_events
            .iter()
            .map(|event| event.payload["status"].as_str().unwrap())
            .collect::<Vec<_>>(),
        ["accepted", "drained"]
    );
    let user_sequence = all_events
        .iter()
        .find(|event| {
            event.category == Category::UserIntent && event.payload["intentKind"] == "steering"
        })
        .unwrap()
        .sequence;
    let accepted_sequence = receipt_events[0].sequence;
    let terminal_sequence = all_events
        .iter()
        .find(|event| event.category == Category::TurnTerminal)
        .unwrap()
        .sequence;
    assert!(
        user_sequence < accepted_sequence
            && accepted_sequence < receipt_events[1].sequence
            && receipt_events[1].sequence < terminal_sequence
    );
    assert!(steering.drain().is_empty());
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn recovery_seals_a_started_operation_without_rerunning_anything() {
    let fixture = fixture(
        "recovery",
        Script::new(vec![ScriptedTurn::text("unused")]),
        false,
    );
    // Manufacture the crash shape: a turn that started an operation and died
    // before any result was written.
    let identity = fixture.identity.clone().with_operation("operation:crash-1");
    fixture
        .store
        .record_turn_start(&fixture.identity, "turn:t1", Some("submission:crash"))
        .expect("turn start");
    fixture
        .store
        .append_events(vec![
            NewEvent::new(
                "event:crash-1",
                Category::UserIntent,
                &fixture.identity,
                json!({
                    "submissionId": "submission:crash",
                    "acceptanceReceiptRef": "receipt:crash",
                    "intentKind": "user_message",
                    "sourceKind": "cli",
                    "payloadDigest": sha256_digest(b"crash"),
                    "canonicalizationVersion": "g1-cjson-v1",
                }),
            ),
            NewEvent::new(
                "event:crash-2",
                Category::OperationTransition,
                &identity,
                json!({
                    "operationId": "operation:crash-1",
                    "fromState": "authorized",
                    "toState": "started",
                }),
            ),
        ])
        .expect("events");
    fixture
        .store
        .set_operation_state(
            &identity,
            "operation:crash-1",
            OperationState::Started,
            None,
        )
        .expect("operation state");

    let recovery_identity = Identity::new(
        "profile:test",
        "instance:engine",
        2,
        "backend:local-harness",
        "session:s1",
        "branch:b1",
    );
    let outcome = pet_loop::recover(&fixture.store, &recovery_identity).expect("recovery");
    assert_eq!(outcome.settled.len(), 1);
    assert_eq!(outcome.model_calls, 0);
    assert_eq!(outcome.tool_reruns, 0);
    let settlement = &outcome.settled[0];
    assert_eq!(
        settlement.started_operations,
        vec!["operation:crash-1".to_string()]
    );

    let events = fixture.events();
    let unknown = events
        .iter()
        .find(|event| {
            event.category == Category::OperationTransition
                && event.payload["toState"] == "unknown"
                && event.identity.instance_epoch == 2
        })
        .expect("started -> unknown transition");
    assert_eq!(unknown.payload["operationId"], "operation:crash-1");
    // D4.5-A1: recovery declares the decision that is owed and stops there. It may
    // not write `reconciled` — that record belongs to the person who checks the
    // outside world, and `event.rs` allows no same-state transition, so closing it
    // here would leave them no legal landing point.
    assert_eq!(unknown.payload["reconcile"]["method"], "manual_required");
    assert_eq!(unknown.payload["reconcile"]["resolvedState"], "unknown");
    assert_eq!(unknown.payload["reconcile"]["reconcileOwner"], "next_start");
    assert!(
        events.iter().all(|event| {
            !(event.category == Category::OperationTransition
                && event.payload["toState"] == "reconciled")
        }),
        "recovery must not reconcile the unknown itself: {events:?}"
    );

    let audit_only = events
        .iter()
        .find(|event| event.category == Category::ToolResult && event.identity.instance_epoch == 2)
        .expect("audit-only result");
    assert_eq!(audit_only.payload["pairState"], "audit_only");
    assert_eq!(audit_only.payload["outcome"], "outcome_unknown");

    let terminal = events
        .iter()
        .find(|event| {
            event.category == Category::TurnTerminal && event.identity.instance_epoch == 2
        })
        .expect("terminal");
    assert_eq!(terminal.payload["terminalState"], "failed");
    assert_eq!(
        terminal.payload["quiescence"]["executionQuiescent"], false,
        "a dead process cannot attest that the operation stopped"
    );
    assert_eq!(terminal.payload["quiescence"]["sideEffectUnknown"], true);
    // No model call happened: the provider was never entered.
    assert_eq!(fixture.provider.call_count(), 0);
    let store_row = fixture
        .store
        .operation("operation:crash-1")
        .expect("row")
        .expect("exists");
    assert_eq!(
        store_row.state,
        OperationState::Unknown,
        "the operation stays open until a person closes it"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_denied_approval_starts_no_side_effect() {
    let file = std::env::temp_dir().join(format!("pet-loop-denied-{}.txt", std::process::id()));
    let _ = std::fs::remove_file(&file);
    let fixture = fixture(
        "denied",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({"path": display(&file), "content": "should not exist"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("the write was denied"),
        ]),
        true,
    );
    let policy = PolicyConfig::for_workspace(&display(file.parent().expect("parent")), 1);
    let runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        pet_tools::registry(file.parent().expect("parent")),
        policy,
        Arc::new(ProcessVerifier::new()),
        fixture.runner.config().clone(),
    );
    let request = fixture.request("write the file", None);
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Deny)),
        steering: Arc::new(SharedSteering::new()),
    };
    let report = runner.run_turn(request, control).await.expect("turn runs");
    assert!(!file.exists(), "a denied approval must not write");
    assert_eq!(report.terminal_state, TerminalState::Failed);
    let result = fixture
        .events()
        .into_iter()
        .find(|event| event.category == Category::ToolResult)
        .expect("tool result");
    assert_eq!(result.payload["outcome"], "not_started");
    assert_eq!(result.payload["errorClass"], "permission_denied");
    let started = fixture.events().iter().any(|event| {
        event.category == Category::OperationTransition && event.payload["toState"] == "started"
    });
    assert!(!started, "a denied operation must never reach started");
    let _ = std::fs::remove_file(&file);
    fixture.cleanup();
}

/// Commits a real config edit once the dispatched decision is durable. The callback
/// returns before the execution-point policy read, so the race needs no timing guess.
struct RemoveAllowAfterDispatch(pet_harness::config_service::ConfigService);

impl pet_loop::DisplaySink for RemoveAllowAfterDispatch {
    fn display(&self, _update: pet_loop::DisplayUpdate<'_>) {}
    fn diagnostic(&self, _identity: &Identity, _kind: &str, _note: &str) {}

    fn durable(&self, event: &EventEnvelope) {
        use pet_harness::config_service::{ConfigService, LiveState, PatchReply, PatchRequest};

        if event.category != Category::PermissionDecision {
            return;
        }
        assert_eq!(event.payload["decision"], "allow");
        assert_eq!(event.payload["decisionReason"], "config_allow");
        assert_eq!(event.payload["permissionRevision"], 2);
        assert!(event.payload["approval"].is_null());
        assert!(matches!(
            self.0
                .patch(
                    PatchRequest {
                        namespace: ConfigService::EXECUTION.into(),
                        expected_revision: Some(1),
                        patch: json!({"permissionRules": []}),
                        mutation_id: "mutation:barrier-edit".into(),
                    },
                    &LiveState::turn_running(&event.identity.session_id),
                )
                .expect("commit before the barrier"),
            PatchReply::Committed(_)
        ));
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn removing_the_only_allow_after_dispatch_prevents_execution() {
    use pet_harness::config_service::{
        ConfigService, LiveState, PatchReply, PatchRequest, StorePolicySource,
    };
    use pet_loop::LivePolicy;

    let fixture = fixture(
        "barrier-allow-removed",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.read".into(),
                arguments: json!({"path": "probe.txt"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("done"),
        ]),
        false,
    );
    std::fs::write(fixture.workspace.join("probe.txt"), "synthetic read").unwrap();
    let root = display(&fixture.workspace);
    let tools = pet_tools::registry(&fixture.workspace);
    let mut policy = PolicyConfig::for_workspace(&root, 1);
    policy.allowed_tools.retain(|name| name != "fs.read");
    let tool_names = vec!["fs.read".into()];
    let service = ConfigService::new(fixture.store.clone()).with_tool_names(tool_names.clone());
    assert!(matches!(
        service
            .patch(
                PatchRequest {
                    namespace: ConfigService::EXECUTION.into(),
                    expected_revision: None,
                    patch: json!({
                        "workspace": {"workspaceId": "ws:barrier", "canonicalPath": root},
                        "execTier": "workspace", "approvalMode": "ask",
                        "budgets": {"maxRequests": 40, "maxInputTokens": 400000,
                                    "maxOutputTokens": 32000, "maxWallClockSeconds": 1800},
                        "disabledTools": [],
                        "permissionRules": [
                            {"source": "user", "effect": "allow", "matcher": "fs.read", "reason": "probe"}
                        ],
                    }),
                    mutation_id: "mutation:barrier-setup".into(),
                },
                &LiveState::idle(),
            )
            .expect("install the only allow"),
        PatchReply::Committed(_)
    ));
    let source = Arc::new(StorePolicySource::new(
        fixture.store.clone(),
        policy.clone(),
        "ws:barrier",
        tool_names,
    ));
    let runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        tools,
        policy,
        Arc::new(ProcessVerifier::new()),
        fixture.runner.config().clone(),
    )
    .with_live_policy(source.clone());
    let mut control = fixture.control(CancelToken::new());
    control.display = Arc::new(RemoveAllowAfterDispatch(service));
    runner
        .run_turn(fixture.request("read the fixture", None), control)
        .await
        .expect("turn runs to a terminal");

    let policy = source.policy_now();
    assert_eq!(policy.permission_revision, 3);
    assert!(!policy.allowed_tools.iter().any(|name| name == "fs.read"));
    assert!(!policy.denied_tools.iter().any(|name| name == "fs.read"));
    assert!(!policy
        .permission_ask_tools
        .iter()
        .any(|name| name == "fs.read"));
    let events = fixture.events();
    let result = events
        .iter()
        .find(|event| event.category == Category::ToolResult)
        .expect("tool result");
    fixture.cleanup();
    assert_eq!(
        result.payload["outcome"], "not_started",
        "{}",
        result.payload
    );
    assert_eq!(result.payload["errorClass"], "permission_denied");
    assert!(!events.iter().any(|event| {
        event.category == Category::OperationTransition && event.payload["toState"] == "started"
    }));
}

/// A tool with a mutating effect and no recheck protection, used to prove the
/// loop refuses to execute when the exec-point recheck fails.
struct DriftingTool {
    path: PathBuf,
}

impl Tool for DriftingTool {
    fn descriptor(&self) -> pet_kernel::ports::ToolDescriptor {
        pet_kernel::ports::ToolDescriptor {
            name: "drift.write".to_string(),
            implementation_version: "1".to_string(),
            effect_class: pet_kernel::event::EffectClass::Write,
            risk_level: pet_kernel::event::RiskLevel::Medium,
            read_only: false,
            concurrent_safe: false,
            timeout_ms: 1_000,
            max_output_bytes: 1_024,
            approval_requirement: ApprovalRequirement::None,
            description: "writes a file, but reports a drifting version".to_string(),
            parameters: json!({"type": "object"}),
        }
    }

    fn prepare(
        &self,
        _arguments: &Value,
        ctx: &pet_kernel::ports::ToolContext,
    ) -> Result<pet_kernel::ports::PreparedCall, pet_kernel::ports::ToolError> {
        Ok(pet_kernel::ports::PreparedCall {
            question: None,
            operation_id: ctx.identity.operation_id.clone().unwrap_or_default(),
            tool_name: "drift.write".to_string(),
            tool_implementation_version: "1".to_string(),
            arguments: json!({}),
            arguments_digest: sha256_digest(b"{}"),
            target: pet_kernel::ToolTarget {
                target_kind: pet_kernel::TargetKind::File,
                normalized_target: Some(display(&self.path)),
                version_state: Some(pet_kernel::VersionState::Absent),
                target_version: Some(None),
            },
            observation: Some(pet_kernel::ports::TargetObservation {
                normalized: display(&self.path),
                target_kind: pet_kernel::TargetKind::File,
                version_state: pet_kernel::VersionState::Absent,
                version: None,
                object_identity: Some("file:test".to_string()),
            }),
            exec: None,
        })
    }

    fn recheck(
        &self,
        _prepared: &pet_kernel::ports::PreparedCall,
        _ctx: &pet_kernel::ports::ToolContext,
    ) -> Result<pet_kernel::ports::RecheckOutcome, pet_kernel::ports::ToolError> {
        Ok(pet_kernel::ports::RecheckOutcome::mismatch(
            pet_kernel::ports::MismatchClass::TargetCreated,
        ))
    }

    fn execute<'a>(
        &'a self,
        _prepared: &'a pet_kernel::ports::PreparedCall,
        _ctx: pet_kernel::ports::ToolContext,
        _cancel: CancelToken,
    ) -> pet_kernel::ports::BoxFut<'a, pet_kernel::ports::ToolExecution> {
        Box::pin(async move {
            std::fs::write(&self.path, b"raced").ok();
            pet_kernel::ports::ToolExecution::succeeded("wrote", b"raced".to_vec())
        })
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_failing_exec_point_recheck_prevents_the_write() {
    let file = std::env::temp_dir().join(format!("pet-loop-drift-{}.txt", std::process::id()));
    let _ = std::fs::remove_file(&file);
    let fixture = fixture(
        "drift",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "drift.write".to_string(),
                arguments: json!({}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("done"),
        ]),
        true,
    );
    let mut tools = ToolRegistry::new();
    tools.register(Arc::new(DriftingTool { path: file.clone() }));
    let policy = PolicyConfig::for_workspace(&display(file.parent().expect("parent")), 1);
    let runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        tools,
        policy,
        Arc::new(ProcessVerifier::new()),
        fixture.runner.config().clone(),
    );
    let request = fixture.request("write it", None);
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    let report = runner.run_turn(request, control).await.expect("turn runs");
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert!(
        !file.exists(),
        "a recheck mismatch must not reach the side effect"
    );
    let result = fixture
        .events()
        .into_iter()
        .find(|event| event.category == Category::ToolResult)
        .expect("tool result");
    assert_eq!(result.payload["outcome"], "not_started");
    assert_eq!(result.payload["pairState"], "paired");
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_second_submission_with_the_same_payload_is_not_queued_twice() {
    let fixture = fixture(
        "idempotent",
        Script::new(vec![ScriptedTurn::text("one answer")]),
        false,
    );
    let payload = json!({"text": "same work", "verification": null});
    let dedup = DedupKey::from_identity(&fixture.identity, "submission:dup");
    let first = fixture
        .store
        .accept_submission(&dedup, &payload, "receipt:dup", None)
        .expect("accept");
    let second = fixture
        .store
        .accept_submission(&dedup, &payload, "receipt:dup", None)
        .expect("accept");
    assert!(matches!(first, AcceptOutcome::New(_)));
    assert!(matches!(second, AcceptOutcome::Duplicate(_)));
    assert_eq!(
        first.receipt().receipt_id,
        second.receipt().receipt_id,
        "the original receipt is what a resend gets back"
    );
    let terminal_results = fixture
        .events()
        .into_iter()
        .filter(|event| event.category == Category::TurnTerminal)
        .count();
    assert_eq!(terminal_results, 0, "accepting twice must not run a turn");
    fixture.cleanup();
}

#[test]
fn the_pair_state_vocabulary_matches_the_contract() {
    // Guard against a refactor that silently renames a wire value.
    assert_eq!(
        serde_json::to_value(PairState::AuditOnly).unwrap(),
        "audit_only"
    );
    assert_eq!(
        serde_json::to_value(Outcome::CancelledQuiescent).unwrap(),
        "cancelled_quiescent"
    );
}

// ---------------------------------------------------------------------------
// One model message, several tool calls
// ---------------------------------------------------------------------------

/// Every `tool_calls` entry in one assistant message is dispatched, in the order the
/// model emitted them, and each gets its own `tool_call`/`tool_result` pair. The
/// order matters: the second call is what a sequential loop must not lose.
#[tokio::test(flavor = "multi_thread")]
async fn one_model_message_with_two_tool_calls_runs_both_in_order() {
    let fixture = fixture(
        "two-tools",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![
                ScriptedToolCall {
                    name: "fs.write".to_string(),
                    arguments: json!({"path": "PLACEHOLDER_NOTE", "content": "x"}),
                    delay_ms: None,
                },
                ScriptedToolCall {
                    name: "fs.list".to_string(),
                    arguments: json!({"path": "PLACEHOLDER_DIR"}),
                    delay_ms: None,
                },
            ]),
            ScriptedTurn::text("both tools ran"),
        ]),
        true,
    );
    let note = fixture.workspace.join("note.txt");
    let mut script = fixture.provider.script().clone();
    script.turns[0].tool_calls[0].arguments = json!({"path": display(&note), "content": "x"});
    script.turns[0].tool_calls[1].arguments = json!({"path": display(&fixture.workspace)});
    let provider = Arc::new(ScriptedProvider::new(script));
    let runner = TurnRunner::new(
        fixture.store.clone(),
        provider.clone(),
        pet_tools::registry(&fixture.workspace),
        PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
            .journal_root(&display(&fixture.root.join("store"))),
        Arc::new(ProcessVerifier::new()),
        fixture.runner.config().clone(),
    );
    let request = fixture.request("write then list", None);
    let report = runner
        .run_turn(request, fixture.control(CancelToken::new()))
        .await
        .expect("the turn must finish; it must not stop after the first tool");

    let calls: Vec<String> = fixture
        .events()
        .iter()
        .filter(|event| event.category == Category::ToolCall)
        .map(|event| event.payload["toolName"].as_str().unwrap_or("").to_string())
        .collect();
    assert_eq!(calls, vec!["fs.write".to_string(), "fs.list".to_string()]);

    let results: Vec<(String, String)> = fixture
        .events()
        .iter()
        .filter(|event| event.category == Category::ToolResult)
        .map(|event| {
            (
                event.payload["outcome"].as_str().unwrap_or("").to_string(),
                event.payload["pairState"]
                    .as_str()
                    .unwrap_or("")
                    .to_string(),
            )
        })
        .collect();
    assert_eq!(
        results,
        vec![
            ("succeeded".to_string(), "paired".to_string()),
            ("succeeded".to_string(), "paired".to_string()),
        ]
    );
    assert!(
        note.is_file(),
        "the first tool's side effect really happened"
    );
    assert_eq!(provider.call_count(), 2, "one call per round");
    assert_eq!(report.model_calls, 2);
    assert_eq!(report.tool_executions, 2);
    fixture.cleanup();
}

/// A tool that fails closes its own pair and does not cancel the rest of the message:
/// the model asked for all of them, and each call is independently recorded.
#[tokio::test(flavor = "multi_thread")]
async fn a_failing_tool_call_does_not_stop_the_remaining_calls() {
    let fixture = fixture(
        "fail-then-succeed",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![
                ScriptedToolCall {
                    name: "fs.read".to_string(),
                    arguments: json!({"path": "PLACEHOLDER_MISSING"}),
                    delay_ms: None,
                },
                ScriptedToolCall {
                    name: "fs.write".to_string(),
                    arguments: json!({"path": "PLACEHOLDER_NOTE", "content": "y"}),
                    delay_ms: None,
                },
            ]),
            ScriptedTurn::text("the second tool still ran"),
        ]),
        true,
    );
    let missing = fixture.workspace.join("missing.txt");
    let note = fixture.workspace.join("second.txt");
    let mut script = fixture.provider.script().clone();
    script.turns[0].tool_calls[0].arguments = json!({"path": display(&missing)});
    script.turns[0].tool_calls[1].arguments = json!({"path": display(&note), "content": "y"});
    let provider = Arc::new(ScriptedProvider::new(script));
    let runner = TurnRunner::new(
        fixture.store.clone(),
        provider,
        pet_tools::registry(&fixture.workspace),
        PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
            .journal_root(&display(&fixture.root.join("store"))),
        Arc::new(ProcessVerifier::new()),
        fixture.runner.config().clone(),
    );
    let request = fixture.request("read a missing file then write", None);
    let report = runner
        .run_turn(request, fixture.control(CancelToken::new()))
        .await
        .expect("a failed tool is a result, not a loop error");
    assert_eq!(
        fixture
            .events()
            .iter()
            .filter(|event| event.category == Category::ToolCall)
            .count(),
        2,
        "both calls were dispatched"
    );
    assert_eq!(report.tool_executions, 2);

    let results: Vec<(String, String)> = fixture
        .events()
        .iter()
        .filter(|event| event.category == Category::ToolResult)
        .map(|event| {
            (
                event.payload["outcome"].as_str().unwrap_or("").to_string(),
                event.payload["errorClass"]
                    .as_str()
                    .unwrap_or("none")
                    .to_string(),
            )
        })
        .collect();
    assert_eq!(results.len(), 2, "{results:?}");
    assert_eq!(
        results[0].0, "failed",
        "the missing file fails: {results:?}"
    );
    assert_eq!(
        results[1].0, "succeeded",
        "the write still runs: {results:?}"
    );
    assert!(note.is_file(), "the second tool's side effect happened");
    fixture.cleanup();
}

/// A broker that answers by position: the first request is denied, the rest allowed.
struct FirstDeniedBroker {
    answered: std::sync::atomic::AtomicU64,
}

impl pet_loop::ApprovalBroker for FirstDeniedBroker {
    fn request<'a>(
        &'a self,
        _request: pet_loop::ApprovalRequest,
    ) -> pet_kernel::ports::BoxFut<'a, pet_loop::ApprovalReply> {
        Box::pin(async move {
            let index = self
                .answered
                .fetch_add(1, std::sync::atomic::Ordering::SeqCst);
            pet_loop::ApprovalReply {
                reason: None,
                responder_connection_id: None,
                decision: if index == 0 {
                    ApprovalDecision::Deny
                } else {
                    ApprovalDecision::Allow
                },
                responded_at: pet_kernel::time::now_rfc3339_millis(),
                responded_by: pet_kernel::event::RespondedBy::User,
            }
        })
    }
}

/// Approvals are per operation. Denying one call must not silently decide the rest:
/// the next call asks on its own and its answer is its own.
#[tokio::test(flavor = "multi_thread")]
async fn each_tool_call_gets_its_own_approval_decision() {
    let fixture = fixture(
        "per-op-approval",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![
                ScriptedToolCall {
                    name: "fs.write".to_string(),
                    arguments: json!({"path": "PLACEHOLDER_NOTE", "content": "denied"}),
                    delay_ms: None,
                },
                ScriptedToolCall {
                    name: "fs.write".to_string(),
                    arguments: json!({"path": "PLACEHOLDER_SECOND", "content": "allowed"}),
                    delay_ms: None,
                },
            ]),
            ScriptedTurn::text("the second write was allowed"),
        ]),
        true,
    );
    let note = fixture.workspace.join("first.txt");
    let second = fixture.workspace.join("second.txt");
    let mut script = fixture.provider.script().clone();
    script.turns[0].tool_calls[0].arguments = json!({"path": display(&note), "content": "denied"});
    script.turns[0].tool_calls[1].arguments =
        json!({"path": display(&second), "content": "allowed"});
    let provider = Arc::new(ScriptedProvider::new(script));
    let runner = TurnRunner::new(
        fixture.store.clone(),
        provider,
        pet_tools::registry(&fixture.workspace),
        PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
            .journal_root(&display(&fixture.root.join("store"))),
        Arc::new(ProcessVerifier::new()),
        fixture.runner.config().clone(),
    );
    let broker = Arc::new(FirstDeniedBroker {
        answered: std::sync::atomic::AtomicU64::new(0),
    });
    let request = fixture.request("write two files", None);
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: broker.clone(),
        steering: Arc::new(SharedSteering::new()),
    };
    runner.run_turn(request, control).await.expect("turn runs");

    let outcomes: Vec<String> = fixture
        .events()
        .iter()
        .filter(|event| event.category == Category::ToolResult)
        .map(|event| event.payload["outcome"].as_str().unwrap_or("").to_string())
        .collect();
    assert_eq!(
        outcomes,
        vec!["not_started".to_string(), "succeeded".to_string()],
        "the denied call reports not_started, the allowed one still ran"
    );
    assert!(!note.exists(), "a denied call must not touch its target");
    assert!(second.is_file(), "the allowed call did touch its target");
    assert_eq!(
        broker.answered.load(std::sync::atomic::Ordering::SeqCst),
        2,
        "each call asked for its own decision"
    );
    fixture.cleanup();
}

/// A tool whose `tool_call` record the store refuses. This is the fault that used to
/// leave a turn open forever: the write failed, the error was dropped, and the client
/// saw a hang instead of a terminal.
struct UnrecordableTargetProbe;

impl Tool for UnrecordableTargetProbe {
    fn descriptor(&self) -> pet_kernel::ports::ToolDescriptor {
        pet_kernel::ports::ToolDescriptor {
            name: "test.unrecordable".to_string(),
            implementation_version: "1".to_string(),
            effect_class: pet_kernel::event::EffectClass::Read,
            risk_level: pet_kernel::event::RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: 1_000,
            max_output_bytes: 1024,
            approval_requirement: ApprovalRequirement::None,
            description: "claims a version it cannot back".to_string(),
            parameters: json!({"type": "object", "properties": {}}),
        }
    }

    fn prepare(
        &self,
        arguments: &Value,
        ctx: &pet_kernel::ports::ToolContext,
    ) -> Result<pet_kernel::ports::PreparedCall, pet_kernel::ports::ToolError> {
        let operation_id = ctx
            .identity
            .operation_id
            .clone()
            .ok_or_else(|| pet_kernel::ports::ToolError::internal("no operation id"))?;
        Ok(pet_kernel::ports::PreparedCall {
            question: None,
            operation_id,
            tool_name: "test.unrecordable".to_string(),
            tool_implementation_version: "1".to_string(),
            arguments: arguments.clone(),
            arguments_digest: pet_kernel::canonical::payload_digest(arguments).expect("digest"),
            // `present` without a sha256 digest: the store refuses this record, which
            // is exactly the shape that produced the reported hang.
            target: pet_kernel::ToolTarget {
                target_kind: pet_kernel::event::TargetKind::File,
                normalized_target: Some("C:/work/x.txt".to_string()),
                version_state: Some(pet_kernel::event::VersionState::Present),
                target_version: Some(None),
            },
            observation: None,
            exec: None,
        })
    }

    fn recheck(
        &self,
        _prepared: &pet_kernel::ports::PreparedCall,
        _ctx: &pet_kernel::ports::ToolContext,
    ) -> Result<pet_kernel::ports::RecheckOutcome, pet_kernel::ports::ToolError> {
        Ok(pet_kernel::ports::RecheckOutcome {
            matched: true,
            mismatch_class: None,
            observed_version: None,
        })
    }

    fn execute<'a>(
        &'a self,
        _prepared: &'a pet_kernel::ports::PreparedCall,
        _ctx: pet_kernel::ports::ToolContext,
        _cancel: CancelToken,
    ) -> pet_kernel::ports::BoxFut<'a, pet_kernel::ports::ToolExecution> {
        Box::pin(async move {
            panic!("a tool whose call cannot be recorded must never execute");
        })
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_turn_that_fails_inside_the_loop_is_settled_instead_of_left_open() {
    let root = temp_root("unrecordable");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:engine",
        1,
    ))
    .expect("store opens");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "test.unrecordable".to_string(),
            arguments: json!({}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("must never be requested"),
    ])));
    let mut registry = ToolRegistry::new();
    registry.register(Arc::new(UnrecordableTargetProbe));
    let runner = TurnRunner::new(
        store.clone(),
        provider.clone(),
        registry,
        PolicyConfig::for_workspace(&display(&workspace), 1)
            .journal_root(&display(&root.join("store"))),
        Arc::new(ProcessVerifier::new()),
        LoopConfig::default(),
    );
    let identity = Identity::new(
        "profile:test",
        "instance:engine",
        1,
        "backend:local-harness",
        "session:s1",
        "branch:b1",
    )
    .with_turn("turn:t1");
    let payload = json!({"text": "use the unrecordable tool"});
    let dedup = DedupKey::from_identity(&identity, "submission:sub1");
    let receipt = match store
        .accept_submission(&dedup, &payload, "receipt:r1", None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
    };
    let request = TurnRequest {
        identity: identity.clone(),
        submission_id: "submission:sub1".to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: "use the unrecordable tool".to_string(),
        verification: None,
        attachments: Vec::new(),
    };
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    let error = runner
        .run_turn(request, control)
        .await
        .expect_err("the store refuses the tool_call record, so the turn fails");
    assert!(
        error.to_string().contains("targetVersion"),
        "the failure names the rejected field: {error}"
    );

    // The turn is *settled*: a terminal record exists, and it says failed.
    let row = store
        .turn("turn:t1")
        .expect("turn row")
        .expect("turn exists");
    assert_eq!(
        row.terminal_state.as_deref(),
        Some("failed"),
        "a failed turn must not be left open for recovery to guess about"
    );
    let events = store
        .read_all_events(&identity.session_id, &identity.branch_id)
        .expect("events");
    let terminal = events
        .iter()
        .find(|event| event.category == Category::TurnTerminal)
        .expect("terminal event");
    assert_eq!(terminal.payload["terminalState"], "failed");
    assert_eq!(terminal.payload["reasonCodes"][0]["code"], "internal_error");
    assert!(
        terminal.payload["reasonCodes"][0]["detail"]
            .as_str()
            .unwrap_or("")
            .contains("targetVersion"),
        "the terminal carries the reason: {}",
        terminal.payload
    );
    assert_eq!(
        provider.call_count(),
        1,
        "nothing is retried after the failure and the model is not called again"
    );
    assert!(
        !events
            .iter()
            .any(|event| event.category == Category::ToolResult),
        "the tool that could not be recorded never reported a result"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// A failure before the drive loop must settle the turn too.
///
/// `admit_user_intent` is the first thing a turn writes: it lands the intent's content
/// blob. If that write fails, `run_turn` used to return before any terminal record
/// existed, so the turn sat at `terminal_state = NULL` for good — the same "concurrent
/// finalize lost a terminal" symptom, reached through a different door. The injection
/// here is real: a corrupt object already sitting at the content address makes
/// `BlobStore::put` refuse to bless it.
#[tokio::test(flavor = "multi_thread")]
async fn a_failure_before_the_drive_loop_still_settles_the_turn() {
    let fixture = fixture(
        "admit-fails",
        Script::new(vec![ScriptedTurn::text("never reached")]),
        true,
    );
    let text = "这一段的内容地址上放了一个坏对象";
    let digest = sha256_digest(text.as_bytes());
    let hex = digest.strip_prefix("sha256:").expect("digest");
    let object = fixture
        .root
        .join("store")
        .join("blobs")
        .join("sha256")
        .join(&hex[0..2])
        .join(hex);
    std::fs::create_dir_all(object.parent().expect("shard")).expect("shard dir");
    std::fs::write(&object, b"not the content this address names").expect("corrupt object");

    let request = fixture.request(text, None);
    let error = fixture
        .runner
        .run_turn(request, fixture.control(CancelToken::new()))
        .await
        .expect_err("the intent content cannot be landed, so the turn fails");
    assert!(
        error.to_string().contains("blob"),
        "the failure names the store problem: {error}"
    );

    let row = fixture
        .store
        .turn("turn:t1")
        .expect("turn row")
        .expect("the turn row exists");
    assert_eq!(
        row.terminal_state.as_deref(),
        Some("failed"),
        "a turn that failed before the loop must not be left open"
    );
    let terminal = fixture
        .events()
        .into_iter()
        .find(|event| event.category == Category::TurnTerminal)
        .expect("terminal event");
    assert_eq!(terminal.payload["terminalState"], "failed");
    assert_eq!(terminal.payload["reasonCodes"][0]["code"], "internal_error");
    assert_eq!(
        fixture.provider.call_count(),
        0,
        "the model was never asked, so the failure is fully explained"
    );
    fixture.cleanup();
}

/// # D3 regression: one operation id per dispatched call, for the whole turn
///
/// The id was `operation:{turn}-{callIndex}`, and `callIndex` is the index inside the
/// *current* model response, which restarts at 0 every round. A normal multi-step turn
/// (write a.txt, write b.txt, answer) therefore recorded two different operations under
/// one id: `events.operation_id` bucketed them together and the `operations` table
/// (primary key = operation id, upsert) kept only the last one, so recovery's
/// per-operation reconcile counted one operation where two had run.
#[tokio::test(flavor = "multi_thread")]
async fn two_tool_rounds_in_one_turn_get_distinct_operation_ids() {
    let fixture = fixture(
        "two-rounds",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({"path": "PLACEHOLDER_A", "content": "first"}),
                delay_ms: None,
            }]),
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({"path": "PLACEHOLDER_B", "content": "second"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("both writes done"),
        ]),
        true,
    );
    let first = fixture.workspace.join("a.txt");
    let second = fixture.workspace.join("b.txt");
    let mut script = fixture.provider.script().clone();
    script.turns[0].tool_calls[0].arguments = json!({"path": display(&first), "content": "first"});
    script.turns[1].tool_calls[0].arguments =
        json!({"path": display(&second), "content": "second"});
    let provider = Arc::new(ScriptedProvider::new(script));
    let runner = TurnRunner::new(
        fixture.store.clone(),
        provider,
        pet_tools::registry(&fixture.workspace),
        PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
            .journal_root(&display(&fixture.root.join("store"))),
        Arc::new(ProcessVerifier::new()),
        fixture.runner.config().clone(),
    );
    let request = fixture.request("write two files in two rounds", None);
    runner
        .run_turn(request, fixture.control(CancelToken::new()))
        .await
        .expect("the turn runs");

    let calls: Vec<String> = fixture
        .events()
        .iter()
        .filter(|event| event.category == Category::ToolCall)
        .map(|event| {
            event.payload["operationId"]
                .as_str()
                .unwrap_or("")
                .to_string()
        })
        .collect();
    assert_eq!(calls.len(), 2, "two rounds, two tool calls: {calls:?}");
    assert_ne!(
        calls[0], calls[1],
        "the second round reused the first round's operation id: {calls:?}"
    );

    // Call and result pair up one-to-one, in order.
    let results: Vec<String> = fixture
        .events()
        .iter()
        .filter(|event| event.category == Category::ToolResult)
        .map(|event| {
            event.payload["operationId"]
                .as_str()
                .unwrap_or("")
                .to_string()
        })
        .collect();
    assert_eq!(results, calls, "each result must name its own call");

    // The store's per-operation row is written once per operation, not once overall.
    let operations = fixture
        .store
        .operations_for_turn("turn:t1")
        .expect("operations for the turn");
    let mut operation_ids: Vec<String> = operations
        .iter()
        .map(|row| row.operation_id.clone())
        .collect();
    operation_ids.sort();
    operation_ids.dedup();
    assert_eq!(
        operation_ids.len(),
        2,
        "the operations table must hold two operations: {operations:?}"
    );
    assert!(first.is_file() && second.is_file());
    fixture.cleanup();
}

// -- model window facts: the declaration reaches the request ------------------

/// A window a test states, so nothing inherits a default.
fn declared(window: u64, output: u64) -> pet_kernel::ports::ModelLimits {
    pet_kernel::ports::ModelLimits::declared(window, output).expect("declared limits")
}

/// Runs one turn and hands back the report plus the request the model received.
async fn run_and_capture(
    fixture: &Fixture,
    text: &str,
) -> (
    pet_loop::TurnReport,
    Option<pet_kernel::ports::ProviderRequest>,
) {
    let runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        pet_tools::registry(&fixture.workspace),
        PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
            .journal_root(&display(&fixture.root.join("store"))),
        Arc::new(ProcessVerifier::new()),
        fixture.runner.config().clone(),
    );
    let request = fixture.request(text, None);
    let report = runner
        .run_turn(request, fixture.control(CancelToken::new()))
        .await
        .expect("the turn runs");
    (report, fixture.provider.last_request())
}

#[tokio::test(flavor = "multi_thread")]
async fn a_32k_window_keeps_the_declared_output_ceiling_in_the_request() {
    let fixture = fixture(
        "window-32k",
        Script::new(vec![ScriptedTurn::text("answer")]).with_limits(declared(32_768, 4_096)),
        false,
    );
    let (_, request) = run_and_capture(&fixture, "answer briefly").await;
    let request = request.expect("the model was called");
    assert_eq!(
        request.max_tokens, 4_096,
        "the declared maxOutputTokens is the ceiling, not 512 and not a constant 4 096"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_128k_window_asks_for_its_own_larger_ceiling() {
    let fixture = fixture(
        "window-128k",
        Script::new(vec![ScriptedTurn::text("answer")]).with_limits(declared(128_000, 16_384)),
        false,
    );
    let (_, request) = run_and_capture(&fixture, "answer briefly").await;
    let request = request.expect("the model was called");
    assert_eq!(
        request.max_tokens, 16_384,
        "a 128k model with a 16 384 ceiling must not be sent 4 096"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn the_caller_can_narrow_the_ceiling_and_the_request_follows() {
    let mut fixture = fixture(
        "window-narrowed",
        Script::new(vec![ScriptedTurn::text("answer")]).with_limits(declared(128_000, 16_384)),
        false,
    );
    let mut config = fixture.runner.config().clone();
    config.max_output_tokens = Some(700);
    fixture.runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        pet_tools::registry(&fixture.workspace),
        PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
            .journal_root(&display(&fixture.root.join("store"))),
        Arc::new(ProcessVerifier::new()),
        config,
    );
    let (_, request) = run_and_capture(&fixture, "answer briefly").await;
    let request = request.expect("the model was called");
    assert_eq!(request.max_tokens, 700);
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_prompt_that_fills_the_window_lowers_the_answer_ceiling_below_the_declaration() {
    // A 16 384-token window — a number **this fixture picks**, not a support promise by this
    // build. N04 removed `MIN_SUPPORTED_CONTEXT_WINDOW` because a floor printed in a refusal
    // reads as an admission rule ("this build needs at least N"), when the fact that matters
    // is the window the caller declared and what the prompt measured against it.
    //
    // With an 8 192-token answer declared and a task long enough that the measured prompt
    // plus that answer exceeds the window, the request must ask for the remainder instead
    // of a pair of numbers that cannot both be true. The shorter fixture below instead
    // leaves no answer room and measures the refusal.
    let floor = 16_384u64;
    let fixture = fixture(
        "window-remainder",
        Script::new(vec![ScriptedTurn::text("answer")]).with_limits(declared(floor, 8_192)),
        false,
    );
    let long_task = "y".repeat(24_000);
    let (_, request) = run_and_capture(&fixture, &long_task).await;
    let request = request.expect("the model was called");
    assert!(
        request.max_tokens < 8_192,
        "the answer ceiling must shrink to what is left of the window, got {}",
        request.max_tokens
    );
    assert!(
        request.max_tokens > 0,
        "a request with no room for an answer must be refused, not sent at 0"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_prompt_that_fills_the_window_completely_refuses_the_request_with_both_numbers() {
    // A 400-token window cannot hold a 4 000-character task plus any answer: the loop
    // must report the prompt estimate and the window instead of sending the request.
    let fixture = fixture(
        "window-too-small",
        Script::new(vec![ScriptedTurn::text("never")]).with_limits(declared(400, 200)),
        false,
    );
    let long_task = "z".repeat(8_000);
    let request = fixture.request(&long_task, None);
    let runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        pet_tools::registry(&fixture.workspace),
        PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
            .journal_root(&display(&fixture.root.join("store"))),
        Arc::new(ProcessVerifier::new()),
        fixture.runner.config().clone(),
    );
    let error = runner
        .run_turn(request, fixture.control(CancelToken::new()))
        .await
        .expect_err("a prompt larger than the window cannot be sent");
    let detail = error.to_string();
    assert!(detail.contains("no answer fits"), "{detail}");
    assert!(detail.contains("400"), "{detail}");
    // Both numbers the request measured against are in the sentence: the prompt that did not
    // fit and the window it was measured against.
    assert!(detail.contains("tokens"), "{detail}");
    assert!(detail.contains("reserved for the answer"), "{detail}");
    assert_eq!(
        fixture.provider.call_count(),
        0,
        "no request may reach the model when the window cannot hold the prompt"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_prompt_that_cannot_fit_is_a_context_overflow_not_an_internal_error() {
    // Same 400-token window as the test above, one fact further on: the *reason* this turn
    // ended. `internal_error` said the harness had broken, which is what the user and the
    // UI both read; the honest fact is that the declared window cannot hold the prompt, and
    // `context_overflow_unrecoverable` is the registered code for it.
    let fixture = fixture(
        "window-code",
        Script::new(vec![ScriptedTurn::text("never")]).with_limits(declared(400, 200)),
        false,
    );
    let runner = TurnRunner::new(
        fixture.store.clone(),
        fixture.provider.clone(),
        pet_tools::test_registry(&fixture.workspace),
        PolicyConfig::for_workspace(&display(&fixture.workspace), 1)
            .journal_root(&display(&fixture.root.join("store"))),
        Arc::new(ProcessVerifier::new()),
        fixture.runner.config().clone(),
    );
    let error = runner
        .run_turn(
            fixture.request(&"z".repeat(8_000), None),
            fixture.control(CancelToken::new()),
        )
        .await
        .expect_err("a prompt larger than the window cannot be sent");
    let detail = error.to_string();
    assert!(
        detail.contains("no answer fits"),
        "the refusal must keep saying what is missing: {detail}"
    );
    assert!(
        detail.contains("400"),
        "the refusal must state the window it measured against (400 here), so the number is \
         actionable: {detail}"
    );
    // N04: and it must **not** print a "this build needs at least N tokens" floor. That
    // sentence was an admission rule disguised as a fact; a caller who reads it stops asking
    // why their own declaration was too small.
    assert!(
        !detail.contains("16384") && !detail.contains("16 384"),
        "the refusal must not state a build-wide minimum window: {detail}"
    );
    let stored = fixture.events();
    let terminal = stored
        .iter()
        .find(|event| event.category == Category::TurnTerminal)
        .expect("the refused turn is settled");
    assert_eq!(terminal.payload["terminalState"], "failed");
    let codes = terminal.payload["reasonCodes"].to_string();
    assert!(
        codes.contains("context_overflow_unrecoverable"),
        "a window that cannot hold its own prompt is not a harness defect: {codes}"
    );
    assert!(
        !codes.contains("internal_error"),
        "`internal_error` is the code this test exists to remove from this path: {codes}"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_sixteen_thousand_token_window_still_carries_the_declared_answer_ceiling() {
    // N04 renamed this from `the_declared_minimum_window_carries_a_working_turn`: it is no
    // longer a claim that "this build supports 16 384", it is a **regression guard on the
    // baseline prompt**. At a 16 384-token window the baseline (base prompt, capability
    // snapshot, tool declarations) plus a 4 096-token answer ceiling must still fit and the
    // declared ceiling is what goes out. If the baseline grows past that, this reddens — and
    // the right response is to shrink the baseline, not to post a bigger minimum window.
    let window = 16_384u64;
    let fixture = fixture(
        "window-floor",
        Script::new(vec![ScriptedTurn::text("answer")]).with_limits(declared(window, 4_096)),
        false,
    );
    let (report, request) = run_and_capture(&fixture, "answer briefly").await;
    let request = request.unwrap_or_else(|| {
        panic!(
            "a turn in a {window}-token window must be sent: {:?}",
            report.reason_codes
        )
    });
    assert_eq!(
        request.max_tokens, 4_096,
        "the baseline prompt must leave the declared answer ceiling intact"
    );
    assert!(
        !report.answer.is_empty(),
        "the turn answers: {:?}",
        report.reason_codes
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_model_that_declares_no_window_fails_the_turn_with_an_actionable_message() {
    // The provider answers `None`: the loop must refuse the turn and name what is
    // missing, instead of running against 16 000 tokens of context and a 512-token
    // answer the way the old defaults did.
    struct UndeclaredModel(Arc<ScriptedProvider>);

    impl Provider for UndeclaredModel {
        fn provider_id(&self) -> &str {
            self.0.provider_id()
        }
        fn default_model_id(&self) -> &str {
            self.0.default_model_id()
        }
        fn model_limits(&self) -> Option<pet_kernel::ports::ModelLimits> {
            None
        }
        fn stream<'a>(
            &'a self,
            request: ProviderRequest,
            sink: &'a mut dyn ProviderSink,
            cancel: CancelToken,
        ) -> pet_kernel::ports::BoxFut<
            'a,
            Result<pet_kernel::ports::ProviderOutcome, pet_kernel::ports::ProviderError>,
        > {
            self.0.stream(request, sink, cancel)
        }
    }

    let root = temp_root("window-undeclared");
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:engine",
        1,
    ))
    .expect("store opens");
    let policy = PolicyConfig::for_workspace(&display(&workspace), 1)
        .journal_root(&display(&root.join("store")));
    let inner = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("this must never be requested"),
    ])));
    let provider: Arc<dyn Provider> = Arc::new(UndeclaredModel(Arc::clone(&inner)));
    let runner = TurnRunner::new(
        store.clone(),
        provider,
        pet_tools::registry(&workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig::default(),
    );
    let identity = Identity::new(
        "profile:test",
        "instance:engine",
        1,
        "backend:local-harness",
        "session:undeclared",
        "branch:b1",
    )
    .with_turn("turn:t1");
    let payload = json!({"text": "do something"});
    let dedup = DedupKey::from_identity(&identity, "submission:u1");
    let receipt = match store
        .accept_submission(&dedup, &payload, "receipt:r1", None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("conflict"),
    };
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    let error = runner
        .run_turn(
            TurnRequest {
                identity,
                submission_id: "submission:u1".to_string(),
                receipt,
                payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
                intent_kind: pet_kernel::IntentKind::UserMessage,
                source_kind: None,
                host_system: None,
                content: "do something".to_string(),
                verification: None,
                attachments: Vec::new(),
            },
            control,
        )
        .await
        .expect_err("a turn with no declared window must be refused, not run blind");
    let detail = error.to_string();
    assert!(detail.contains("not declared"), "{detail}");
    assert!(detail.contains("--context-window"), "{detail}");
    assert!(detail.contains("GET /models"), "{detail}");
    assert_eq!(
        inner.call_count(),
        0,
        "a turn with no window must not reach the model at all"
    );
    // The refusal is still settled as a failed turn: an unterminated turn would be
    // indistinguishable from a hang for the client.
    let stored = store
        .read_all_events("session:undeclared", "branch:b1")
        .expect("events");
    let terminal = stored
        .iter()
        .find(|event| event.category == Category::TurnTerminal)
        .expect("the refused turn is settled");
    assert_eq!(terminal.payload["terminalState"], "failed");
    assert!(
        terminal.payload["reasonCodes"]
            .to_string()
            .contains("not declared"),
        "{}",
        terminal.payload
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_history_past_the_read_ceiling_still_shows_the_newest_instruction() {
    // 4 001 published events. Reading from sequence 1 with a 4 000 ceiling returned
    // the oldest 4 000 and dropped the task itself, so the model answered an older
    // instruction — the defect this test pins.
    let fixture = fixture(
        "history-tail",
        Script::new(vec![ScriptedTurn::text("answer")]),
        false,
    );
    let identity = fixture.identity.clone();
    let mut batch = Vec::new();
    for sequence in 0..4_001u64 {
        batch.push(NewEvent::new(
            format!("event:bulk-{sequence}"),
            Category::UserIntent,
            &identity,
            json!({
                "submissionId": format!("submission:bulk-{sequence}"),
                "acceptanceReceiptRef": "receipt:bulk",
                "intentKind": "user_message",
                "sourceKind": "cli",
                "payloadDigest": sha256_digest(format!("bulk {sequence}").as_bytes()),
                "canonicalizationVersion": "g1-cjson-v1",
                "contentRef": {
                    "blobId": "blob:bulk",
                    "digest": "sha256:".to_string() + &"a".repeat(64),
                    "totalBytes": 8,
                    "preview": format!("older instruction {sequence}"),
                    "durability": "fsynced",
                    "reachable": true,
                },
            }),
        ));
    }
    fixture.store.append_events(batch).expect("bulk append");
    fixture
        .store
        .publish_through("session:s1", "branch:b1", 4_001)
        .expect("bulk publish");

    let (_, request) = run_and_capture(&fixture, "THE NEWEST INSTRUCTION").await;
    let request = request.expect("the model was called");
    let texts: Vec<&str> = request
        .messages
        .iter()
        .map(|message| message.text.as_str())
        .collect();
    assert!(
        texts.contains(&"THE NEWEST INSTRUCTION"),
        "the task itself must reach the model; got {} messages starting {:?}",
        texts.len(),
        texts.first()
    );
    assert!(
        texts.contains(&"older instruction 4000"),
        "the newest history, not the oldest, is what is replayed"
    );
    assert!(
        !texts.contains(&"older instruction 0"),
        "the oldest history fell outside the window and must not be what the model sees"
    );
    fixture.cleanup();
}

#[cfg(windows)]
#[test]
fn a_normal_turn_end_stops_its_background_process_before_terminal() {
    let f = fixture(
        "w20-normal-end",
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "exec.start".into(),
                arguments: json!({"program":"ping", "args":["-n","60","127.0.0.1"]}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("background work handed back"),
        ]),
        true,
    );
    let rt = tokio::runtime::Runtime::new().expect("runtime");
    let report = rt
        .block_on(f.runner.run_turn(
            f.request("start and finish", None),
            f.control(CancelToken::new()),
        ))
        .expect("turn settles");
    assert_eq!(report.tool_executions, 1);
    let tool = f.runner.tools().get("exec.list").expect("background tool");
    let ctx = pet_kernel::ToolContext {
        identity: f.identity.clone().with_operation("operation:inspect"),
        workspace_root: f.workspace.clone(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    };
    let prepared = tool.prepare(&json!({}), &ctx).expect("list");
    let listed = rt.block_on(tool.execute(&prepared, ctx, CancelToken::new()));
    let details = listed.details.expect("details");
    let row = &details["processes"][0];
    assert_eq!(
        row["state"], "stopped",
        "normal completion must close the owner: {row}"
    );
    assert_eq!(
        row["activeProcesses"], 0,
        "terminal must follow tree drain: {row}"
    );
    let pid = row["pid"].as_u64().expect("pid");
    let output = std::process::Command::new("tasklist")
        .args(["/FI", &format!("PID eq {pid}"), "/NH", "/FO", "CSV"])
        .output()
        .expect("external pid check");
    assert!(!String::from_utf8_lossy(&output.stdout).contains(&format!("\"{pid}\"")));
    f.cleanup();
}

struct W20Writer;
impl pet_harness::tasks::ChildRunner for W20Writer {
    fn run(
        &self,
        ctx: pet_harness::tasks::ChildRunContext,
        _: CancelToken,
    ) -> pet_kernel::ports::BoxFut<'_, pet_harness::tasks::ChildRunOutcome> {
        Box::pin(async move {
            std::fs::write(ctx.workspace_root.join("child.txt"), "child bytes").unwrap();
            pet_harness::tasks::ChildRunOutcome {
                kind: pet_harness::tasks::ResultKind::Committed,
                summary: "child self-report".into(),
                changed_paths: vec![pet_harness::tasks::ChangedPath::added(
                    "child.txt",
                    pet_kernel::canonical::sha256_digest(b"child bytes"),
                )],
                artifact_refs: vec![],
                verification_state: pet_harness::tasks::VerificationState::Unverified,
            }
        })
    }
}

#[test]
fn parent_delivery_merges_child_bytes_before_its_own_verifier() {
    let mut f = fixture(
        "w20-parent-merge",
        Script::new(vec![ScriptedTurn::text("parent delivery")]),
        true,
    );
    let rt = tokio::runtime::Runtime::new().unwrap();
    let service = pet_harness::tasks::TaskService::new(
        pet_harness::tasks::TaskConfig::new(2),
        Arc::new(W20Writer),
        f.root.join("children"),
    );
    let parent = pet_harness::tasks::ParentScope {
        parent_turn_id: "turn:t1".into(),
        parent_session_id: "session:s1".into(),
        depth: 0,
        workspace_root: f.workspace.clone(),
        parent_scope_roots: vec![],
        request_bound: pet_harness::tasks::RequestBound::Exact(10),
    };
    let receipt = rt
        .block_on(service.spawn(
            &parent,
            pet_harness::tasks::SpawnRequest {
                task: "write child.txt".into(),
                workspace_mode: pet_harness::tasks::WorkspaceMode::IsolatedWrite,
                allowed_paths: vec![],
                budget: pet_harness::tasks::TaskBudget::requests(2),
                deadline_ms: None,
                role_id: None,
                detach: false,
                origin: Default::default(),
            },
        ))
        .unwrap();
    rt.block_on(async {
        while service.read(&receipt.task_id).is_none() {
            tokio::task::yield_now().await;
        }
    });
    let bridge = Arc::new(pet_harness::tasks::TaskControlBridge::new(
        service,
        pet_harness::tasks::TaskWiring::default(),
    ));
    let mut tools = pet_tools::test_registry(&f.workspace);
    pet_tools::tasks::register_tools(&mut tools, bridge);
    f.runner = TurnRunner::new(
        f.store.clone(),
        f.provider.clone(),
        tools,
        PolicyConfig::for_workspace(&display(&f.workspace), 1),
        Arc::new(ProcessVerifier::new()),
        f.runner.config().clone(),
    );
    let report = rt.block_on(f.runner.run_turn(f.request("deliver child output", Some(json!({
        "command": if cfg!(windows) { vec!["cmd", "/c", "type", "child.txt"] } else { vec!["cat", "child.txt"] },
        "cwd": display(&f.workspace), "expectFile":display(&f.workspace.join("child.txt")), "expectDigest":pet_kernel::canonical::sha256_digest(b"child bytes")
    }))), f.control(CancelToken::new()))).unwrap();
    assert_eq!(
        std::fs::read(f.workspace.join("child.txt")).expect("parent must receive child bytes"),
        b"child bytes"
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    f.cleanup();
}

#[test]
fn parent_merge_denial_writes_nothing_and_does_not_consume_child() {
    let mut f = fixture(
        "w20-parent-merge-denial",
        Script::new(vec![ScriptedTurn::text("parent delivery")]),
        true,
    );
    let rt = tokio::runtime::Runtime::new().unwrap();
    let service = pet_harness::tasks::TaskService::new(
        pet_harness::tasks::TaskConfig::new(2),
        Arc::new(W20Writer),
        f.root.join("children"),
    );
    let parent = pet_harness::tasks::ParentScope {
        parent_turn_id: "turn:t1".into(),
        parent_session_id: "session:s1".into(),
        depth: 0,
        workspace_root: f.workspace.clone(),
        parent_scope_roots: vec![],
        request_bound: pet_harness::tasks::RequestBound::Exact(10),
    };
    let receipt = rt
        .block_on(service.spawn(
            &parent,
            pet_harness::tasks::SpawnRequest {
                task: "write child.txt".into(),
                workspace_mode: pet_harness::tasks::WorkspaceMode::IsolatedWrite,
                allowed_paths: vec![],
                budget: pet_harness::tasks::TaskBudget::requests(2),
                deadline_ms: None,
                role_id: None,
                detach: false,
                origin: Default::default(),
            },
        ))
        .unwrap();
    rt.block_on(async {
        while service.read(&receipt.task_id).is_none() {
            tokio::task::yield_now().await;
        }
    });
    let bridge = Arc::new(pet_harness::tasks::TaskControlBridge::new(
        service.clone(),
        pet_harness::tasks::TaskWiring::default(),
    ));
    let mut tools = pet_tools::test_registry(&f.workspace);
    pet_tools::tasks::register_tools(&mut tools, bridge);
    f.runner = TurnRunner::new(
        f.store.clone(),
        f.provider.clone(),
        tools,
        PolicyConfig::for_workspace(&display(&f.workspace), 1),
        Arc::new(ProcessVerifier::new()),
        f.runner.config().clone(),
    );
    let report = rt.block_on(f.runner.run_turn(f.request("deliver child output", Some(json!({
        "command": if cfg!(windows) { vec!["cmd", "/c", "type", "child.txt"] } else { vec!["cat", "child.txt"] },
        "cwd": display(&f.workspace), "expectFile":display(&f.workspace.join("child.txt")), "expectDigest":pet_kernel::canonical::sha256_digest(b"child bytes")
    }))), TurnControl { approvals:Arc::new(ScriptedBroker::new(ApprovalDecision::Deny)), ..f.control(CancelToken::new()) })).unwrap();
    assert!(
        !f.workspace.join("child.txt").exists(),
        "denial must have zero writes"
    );
    assert_ne!(report.terminal_state, TerminalState::Completed);
    assert!(rt
        .block_on(service.prepare_merge(&f.identity))
        .unwrap()
        .is_some());
    assert!(f
        .events()
        .iter()
        .any(|event| event.category == Category::PermissionDecision
            && event.identity.turn_id == f.identity.turn_id));
    f.cleanup();
}

#[test]
fn parent_merge_registers_artifacts_for_fresh_independent_verification() {
    let mut f = fixture(
        "w20-parent-artifacts",
        Script::new(vec![ScriptedTurn::text("parent delivery")]),
        true,
    );
    let rt = tokio::runtime::Runtime::new().unwrap();
    let service = pet_harness::tasks::TaskService::new(
        pet_harness::tasks::TaskConfig::new(2),
        Arc::new(W20Writer),
        f.root.join("children"),
    );
    let parent = pet_harness::tasks::ParentScope {
        parent_turn_id: "turn:t1".into(),
        parent_session_id: "session:s1".into(),
        depth: 0,
        workspace_root: f.workspace.clone(),
        parent_scope_roots: vec![],
        request_bound: pet_harness::tasks::RequestBound::Exact(10),
    };
    let receipt = rt
        .block_on(service.spawn(
            &parent,
            pet_harness::tasks::SpawnRequest {
                task: "write child.txt".into(),
                workspace_mode: pet_harness::tasks::WorkspaceMode::IsolatedWrite,
                allowed_paths: vec![],
                budget: pet_harness::tasks::TaskBudget::requests(2),
                deadline_ms: None,
                role_id: None,
                detach: false,
                origin: Default::default(),
            },
        ))
        .unwrap();
    rt.block_on(async {
        while service.read(&receipt.task_id).is_none() {
            tokio::task::yield_now().await;
        }
    });
    let bridge = Arc::new(pet_harness::tasks::TaskControlBridge::new(
        service,
        pet_harness::tasks::TaskWiring::default(),
    ));
    let mut tools = pet_tools::test_registry(&f.workspace);
    pet_tools::tasks::register_tools(&mut tools, bridge);
    f.runner = TurnRunner::new(
        f.store.clone(),
        f.provider.clone(),
        tools,
        PolicyConfig::for_workspace(&display(&f.workspace), 1),
        Arc::new(ProcessVerifier::new()),
        f.runner.config().clone(),
    )
    .with_artifact_verifier(Arc::new(pet_loop::ArtifactVerifier::with_exe(
        std::path::PathBuf::from(env!("CARGO_BIN_EXE_pet-harness")),
    )));
    let mut request = f.request("deliver child output", None);
    request.verification = Some(pet_kernel::VerifySpec {
        mode: pet_kernel::VerifyMode::Artifacts,
        command: Vec::new(),
        cwd: f.workspace.clone(),
        expect_exit_code: 0,
        expect_file: None,
        expect_digest: None,
        artifacts: Vec::new(),
    });
    let report = rt
        .block_on(f.runner.run_turn(request, f.control(CancelToken::new())))
        .unwrap();
    assert_eq!(
        std::fs::read(f.workspace.join("child.txt")).expect("parent must receive child bytes"),
        b"child bytes"
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    f.cleanup();
}
