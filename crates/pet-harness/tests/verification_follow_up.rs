//! A verdict that is not a pass is a finding, not necessarily the end of the turn.
//!
//! The failure this covers: the model answered, an independent process ran the
//! declared check, the check failed — and the turn ended `failed·verification_failed`
//! without the model ever learning what failed. The verifier had already written which
//! paths and checks it rejected; the one actor able to fix them was never told.
//!
//! The rule these tests pin, ported from the upstream stop hook (exit 2 → stderr
//! becomes a follow-up) and from its goal evaluator ("verify the facts yourself;
//! `CONTINUE:` with the items still missing"), is:
//!
//! - a failed verdict is made durable, its finding is written into the same turn as a
//!   follow-up user intent, and the model answers again;
//! - the verifier runs again after every answer, at most three follow-ups, and only a
//!   run that passes completes the turn;
//! - each attempt keeps its own `verificationId`, evidence ids and result blob — a
//!   later attempt never reads as a rewrite of an earlier one, and the terminal names
//!   the last attempt;
//! - a turn that was cancelled, ran out of budget, whose approval was refused, or
//!   whose operation outcome is unknown issues no follow-up at all: those keep their
//!   existing terminals;
//! - a turn with no verification spec behaves exactly as before.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::{Category, EffectClass, EventEnvelope, RiskLevel, TerminalState};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, PermissionMode, PreparedCall, RecheckOutcome, ToolDescriptor,
    ToolError, ToolExecution, VerificationOutcome, Verifier, VerifyContext,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity, Role};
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
            "pet-followup-{label}-{}-{}",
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

/// The verifier, wrapped so the tests can count runs and record which attempt each run
/// was filed under. `cancel_on_run` is how a cancellation is made to arrive *during*
/// verification without a sleep: the token is signalled inside `verify`.
struct RecordingVerifier {
    inner: ProcessVerifier,
    runs: AtomicU64,
    attempts: Mutex<Vec<String>>,
    cancel_on_run: Mutex<Option<CancelToken>>,
}

impl RecordingVerifier {
    fn new() -> RecordingVerifier {
        RecordingVerifier {
            inner: ProcessVerifier::new(),
            runs: AtomicU64::new(0),
            attempts: Mutex::new(Vec::new()),
            cancel_on_run: Mutex::new(None),
        }
    }

    fn runs(&self) -> u64 {
        self.runs.load(Ordering::SeqCst)
    }

    fn attempts(&self) -> Vec<String> {
        self.attempts.lock().expect("attempts").clone()
    }

    fn cancel_on_every_run(&self, token: CancelToken) {
        *self.cancel_on_run.lock().expect("cancel hook") = Some(token);
    }
}

impl Verifier for RecordingVerifier {
    fn verify<'a>(&'a self, ctx: VerifyContext) -> BoxFut<'a, Result<VerificationOutcome, String>> {
        let attempt = self.runs.fetch_add(1, Ordering::SeqCst) + 1;
        self.attempts
            .lock()
            .expect("attempts")
            .push(ctx.verification_id.clone());
        // The loop must file every run under its own attempt, and the first run keeps
        // the plain id: that is the whole "no attempt overwrites another" claim, and it
        // is checked at the port rather than inferred from the records afterwards.
        let expected_id = if attempt == 1 {
            format!("verification:{}", suffix(&ctx.turn_id))
        } else {
            format!("verification:{}-attempt-{attempt}", suffix(&ctx.turn_id))
        };
        assert_eq!(ctx.verification_id, expected_id);
        if let Some(token) = self.cancel_on_run.lock().expect("cancel hook").clone() {
            token.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
        }
        self.inner.verify(ctx)
    }
}

fn suffix(namespaced: &str) -> String {
    namespaced
        .split_once(':')
        .map(|(_, rest)| rest.to_string())
        .unwrap_or_else(|| namespaced.to_string())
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
        let store = Store::open(StoreOptions::new(
            layout.root.join("store"),
            "profile:test",
            "instance:follow-up",
            1,
        ))
        .expect("store opens");
        let tools = pet_tools::registry(&layout.workspace);
        Fixture {
            layout,
            store,
            provider: Arc::new(ScriptedProvider::new(script)),
            verifier: Arc::new(RecordingVerifier::new()),
            identity: Identity::new(
                "profile:test",
                "instance:follow-up",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
            tools,
        }
    }

    fn with_tool(mut self, tool: Arc<dyn pet_kernel::ports::Tool>) -> Fixture {
        self.tools.register(tool);
        self
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.layout.root);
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
        tweak(&mut config);
        TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            self.tools.clone(),
            PolicyConfig::for_workspace(&display(&self.layout.workspace), 1)
                .journal_root(&display(&self.layout.root.join("store"))),
            self.verifier.clone(),
            config,
        )
    }

    fn control(&self, cancel: CancelToken, approvals: ApprovalDecision) -> TurnControl {
        TurnControl {
            cancel,
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(approvals)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    /// A submission whose declared verification passes only when `report.txt` holds
    /// `expected_content`. `None` declares no verification at all.
    fn request(&self, text: &str, expected_content: Option<&str>) -> TurnRequest {
        let verification =
            expected_content.map(|content| verification_for(&self.layout.file, content));
        self.request_with(text, verification)
    }

    /// A submission whose declared verification is exactly `verification`: the shape a
    /// real check has, where the failing thing is the command's own exit status and its
    /// own words rather than a file digest.
    fn request_with(&self, text: &str, verification: Option<Value>) -> TurnRequest {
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

    fn user_intents(&self) -> Vec<EventEnvelope> {
        self.events()
            .into_iter()
            .filter(|event| event.category == Category::UserIntent)
            .collect()
    }

    fn evidence_events(&self) -> Vec<EventEnvelope> {
        self.events()
            .into_iter()
            .filter(|event| event.category == Category::VerificationEvidence)
            .collect()
    }

    /// Every message the model was asked with, concatenated: the only honest way to
    /// assert that the finding reached the model rather than the record.
    fn last_prompt(&self) -> String {
        let request = self.provider.last_request().expect("a model request");
        request
            .messages
            .iter()
            .filter(|message| message.role == Role::User)
            .map(|message| message.text.clone())
            .collect::<Vec<_>>()
            .join("\n---\n")
    }

    fn blob_json(&self, digest: &str) -> Value {
        let bytes = self.store.get_blob(digest).expect("blob readable");
        serde_json::from_slice(&bytes).expect("blob is JSON")
    }
}

fn verification_for(file: &Path, expected_content: &str) -> Value {
    let workspace = file.parent().expect("parent");
    json!({
        "command": ["cmd", "/c", "type", pet_kernel::paths::native_path(&display(file))],
        "cwd": display(workspace),
        "expectExitCode": 0,
        "expectFile": display(file),
        "expectDigest": sha256_digest(expected_content.as_bytes()),
    })
}

/// A check that is a real program: it prints its findings and sets an exit status, the
/// way `latexmk`, `cargo test` and `pytest` do. `expectExitCode` is 0 while the script
/// exits non-zero, so the *command itself* is the failing check.
fn failing_check(script: &Path) -> Value {
    json!({
        "command": ["cmd", "/c", pet_kernel::paths::native_path(&display(script))],
        "cwd": display(script.parent().expect("parent")),
        "expectExitCode": 0,
    })
}

/// Writes the check script: `lines` to stdout, `stderr` to stderr, then `exit code`.
fn write_check_script(
    workspace: &Path,
    name: &str,
    lines: &[String],
    stderr: &[String],
    code: i32,
) -> PathBuf {
    if cfg!(windows) {
        let path = workspace.join(format!("{name}.bat"));
        let mut body = String::from("@echo off\r\n");
        for line in lines {
            body.push_str(&format!("echo {line}\r\n"));
        }
        for line in stderr {
            body.push_str(&format!("echo {line} 1>&2\r\n"));
        }
        body.push_str(&format!("exit /b {code}\r\n"));
        std::fs::write(&path, body).expect("check script");
        path
    } else {
        let path = workspace.join(format!("{name}.sh"));
        let mut body = String::from("#!/bin/sh\n");
        for line in lines {
            body.push_str(&format!("echo '{line}'\n"));
        }
        for line in stderr {
            body.push_str(&format!("echo '{line}' >&2\n"));
        }
        body.push_str(&format!("exit {code}\n"));
        std::fs::write(&path, body).expect("check script");
        path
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

fn contract_validator(name: &str) -> jsonschema::Validator {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(|path| path.parent())
        .expect("workspace root")
        .join("contracts")
        .join(name);
    let text = std::fs::read_to_string(&path).unwrap_or_else(|error| {
        panic!("cannot read {}: {error}", path.display());
    });
    let schema: Value = serde_json::from_str(&text).expect("schema JSON");
    jsonschema::validator_for(&schema).expect("schema compiles")
}

/// The follow-up intent is a new event shape and the verification result now carries a
/// captured command summary, so both are checked against the shipped schemas rather
/// than against a reading of them.
fn assert_contracts_hold(fixture: &Fixture) {
    let validator = contract_validator("events.schema.json");
    for event in fixture.events() {
        let value = serde_json::to_value(&event).expect("event serializes");
        let errors: Vec<String> = validator
            .iter_errors(&value)
            .map(|error| format!("{error} at {}", error.instance_path))
            .collect();
        assert!(
            errors.is_empty(),
            "event {} ({:?}) is not schema-valid:\n{}",
            event.event_id,
            event.category,
            errors.join("\n")
        );
    }
    let verification = contract_validator("verification.schema.json");
    for event in fixture.evidence_events() {
        let digest = event.payload["verificationResultDigest"]
            .as_str()
            .expect("result digest");
        let result = fixture.blob_json(digest);
        let errors: Vec<String> = verification
            .iter_errors(&result)
            .map(|error| format!("{error} at {}", error.instance_path))
            .collect();
        assert!(
            errors.is_empty(),
            "verification result {} is not schema-valid:\n{}",
            event.payload["verificationId"],
            errors.join("\n")
        );
    }
}

fn reason_detail(report: &pet_loop::TurnReport) -> String {
    report
        .reason_codes
        .first()
        .and_then(|code| code.detail.clone())
        .unwrap_or_default()
}

// ---------------------------------------------------------------------------
// The follow-up itself
// ---------------------------------------------------------------------------

/// The failure that started this: the model answered, the check said no, and nobody
/// told the model. Here the finding reaches it, it fixes the file, and the *second*
/// independent run is what completes the turn.
#[tokio::test(flavor = "multi_thread")]
async fn the_finding_reaches_the_model_and_the_second_answer_completes() {
    let layout = Layout::new("passes-second-time");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "a draft")]),
        ScriptedTurn::text("the report is written"),
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "the final version")]),
        ScriptedTurn::text("the report now matches the criteria"),
    ]);
    let fixture = Fixture::new(layout, script);
    let report = fixture
        .runner(|_| {})
        .run_turn(
            fixture.request("write the report", Some("the final version")),
            fixture.control(CancelToken::new(), ApprovalDecision::Allow),
        )
        .await
        .expect("the turn ends");

    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.reason_codes[0].code, "completed_verified");
    assert_eq!(
        report.verification_id.as_deref(),
        Some("verification:t1-attempt-2"),
        "the terminal must name the run that decided it"
    );
    assert_eq!(report.model_calls, 4, "{report:?}");
    assert_eq!(
        fixture.verifier.runs(),
        2,
        "the verifier runs again after the model acts"
    );
    assert_eq!(
        std::fs::read_to_string(&fixture.layout.file).expect("file"),
        "the final version"
    );

    // The finding, in the model's own prompt: a path, a check and the refusal.
    let prompt = fixture.last_prompt();
    assert!(
        prompt.contains("did not accept it"),
        "the model was never told the claim was refused: {prompt}"
    );
    assert!(
        prompt.contains(&display(&fixture.layout.file)),
        "the feedback must name the file the check read: {prompt}"
    );
    assert!(
        prompt.contains("checks that did not pass"),
        "the feedback must name the failing checks: {prompt}"
    );
    assert!(
        prompt.contains("sha256:"),
        "the feedback must carry the expected digest: {prompt}"
    );

    // Exactly one follow-up: Category stays UserIntent, marked as machine steering not human input.
    let intents = fixture.user_intents();
    assert_eq!(intents.len(), 2, "the task plus one follow-up: {intents:?}");
    let follow_up = &intents[1];
    assert_eq!(follow_up.payload["intentKind"], "steering");
    assert_eq!(follow_up.payload["sourceKind"], "integration");
    assert_eq!(
        follow_up.payload["applicationSource"]["machine"]["subtype"],
        json!("verification-followup")
    );
    assert_eq!(
        follow_up.payload["submissionId"],
        "submission:t1-verification-followup-1"
    );
    assert!(
        follow_up.payload["acceptanceReceiptRef"]
            .as_str()
            .is_some_and(|reference| !reference.is_empty()),
        "the follow-up must cite an accepted receipt: {}",
        follow_up.payload
    );
    assert!(
        follow_up.payload["payloadDigest"]
            .as_str()
            .unwrap_or_default()
            .starts_with("sha256:"),
        "the follow-up payload is digested like any other submission: {}",
        follow_up.payload
    );
    // What the record holds is what the model was asked with, byte for byte.
    let recorded = follow_up.payload["contentRef"]["digest"]
        .as_str()
        .map(|digest| fixture.store.get_blob(digest).expect("follow-up blob"))
        .map(|bytes| String::from_utf8(bytes).expect("utf-8"))
        .expect("content reference");
    assert!(recorded.contains("checks that did not pass"), "{recorded}");
    assert!(
        prompt.contains(recorded.trim_end_matches('\n')),
        "the model's prompt does not carry the recorded finding"
    );

    // The announcement is the final answer, covered by the passing run.
    let delivery = fixture
        .events()
        .into_iter()
        .find(|event| event.category == Category::Delivery)
        .expect("delivery");
    assert_eq!(delivery.payload["partial"], false);
    assert_eq!(
        delivery.payload["verificationId"],
        "verification:t1-attempt-2"
    );
    assert_contracts_hold(&fixture);
    fixture.cleanup();
}

/// Nothing changes between two runs, so both findings are identical — and the records
/// must still be two records. A shared id would make attempt 2 read as a rewrite of
/// attempt 1, and the turn would lose the history of what the verifier said when.
#[tokio::test(flavor = "multi_thread")]
async fn each_attempt_keeps_its_own_id_and_evidence() {
    let layout = Layout::new("evidence-per-attempt");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "a draft")]),
        ScriptedTurn::text("the report is written"),
    ]);
    let fixture = Fixture::new(layout, script);
    let report = fixture
        .runner(|_| {})
        .run_turn(
            fixture.request("write the report", Some("the final version")),
            fixture.control(CancelToken::new(), ApprovalDecision::Allow),
        )
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    let evidence = fixture.evidence_events();
    assert_eq!(
        evidence.len(),
        4,
        "one record per run, none overwritten: {evidence:?}"
    );
    let ids: Vec<String> = evidence
        .iter()
        .map(|event| event.payload["verificationId"].to_string())
        .collect();
    assert_eq!(
        ids,
        vec![
            "\"verification:t1\"".to_string(),
            "\"verification:t1-attempt-2\"".to_string(),
            "\"verification:t1-attempt-3\"".to_string(),
            "\"verification:t1-attempt-4\"".to_string(),
        ]
    );
    for event in &evidence {
        let verification_id = event.payload["verificationId"]
            .as_str()
            .expect("verification id");
        let digest = event.payload["verificationResultDigest"]
            .as_str()
            .expect("result digest");
        let result = fixture.blob_json(digest);
        assert_eq!(
            result["verificationId"], verification_id,
            "the record an attempt points at must be that attempt's"
        );
        assert_eq!(result["verdict"], "failed");
        let suffix = verification_id
            .split_once(':')
            .map(|(_, rest)| rest)
            .expect("namespaced id");
        for entry in result["evidence"].as_array().expect("evidence array") {
            let evidence_id = entry["evidenceId"].as_str().expect("evidence id");
            assert!(
                evidence_id.starts_with(&format!("evidence:{suffix}")),
                "{evidence_id} does not belong to {verification_id}"
            );
        }
    }
    assert_eq!(
        report.verification_id.as_deref(),
        Some("verification:t1-attempt-4"),
        "the terminal names the last attempt"
    );
    assert_contracts_hold(&fixture);
    fixture.cleanup();
}

/// A model that cannot fix the finding must not spend the turn on it: three
/// follow-ups, then the turn fails with the whole history on the record.
#[tokio::test(flavor = "multi_thread")]
async fn a_model_that_never_fixes_it_stops_after_three_follow_ups() {
    let layout = Layout::new("never-passes");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "a draft")]),
        ScriptedTurn::text("the report is written"),
    ]);
    let fixture = Fixture::new(layout, script);
    let report = fixture
        .runner(|_| {})
        .run_turn(
            fixture.request("write the report", Some("the final version")),
            fixture.control(CancelToken::new(), ApprovalDecision::Allow),
        )
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.exit_code, 1);
    assert_eq!(report.reason_codes[0].code, "verification_failed");
    assert_eq!(
        report.verification_id.as_deref(),
        Some("verification:t1-attempt-4"),
        "the failed terminal is tied to the last attempt"
    );
    assert_eq!(
        report.verification_verdict,
        Some(pet_kernel::Verdict::Failed),
        "the report states the verdict the last attempt returned"
    );
    let detail = reason_detail(&report);
    assert!(
        detail.contains("4 attempt(s)") && detail.contains("3 follow-up(s) used of at most 3"),
        "the terminal must say how many attempts were made and why no more: {detail}"
    );
    assert!(
        detail.contains("blob:sha256:"),
        "the terminal must cite the last attempt's evidence: {detail}"
    );
    assert!(detail.chars().count() <= 1024, "detail cap: {detail}");

    assert_eq!(report.model_calls, 5, "{report:?}");
    assert_eq!(
        fixture.provider.call_count(),
        4 + 1,
        "three follow-ups, one request each, on top of the two of the first answer"
    );
    assert_eq!(fixture.verifier.runs(), 4, "every answer is checked again");
    assert_eq!(
        fixture.user_intents().len(),
        4,
        "the task plus three follow-ups"
    );
    assert_eq!(
        fixture.verifier.attempts(),
        vec![
            "verification:t1".to_string(),
            "verification:t1-attempt-2".to_string(),
            "verification:t1-attempt-3".to_string(),
            "verification:t1-attempt-4".to_string(),
        ]
    );

    // The draft is still delivered, and still marked as a draft.
    let delivery = fixture
        .events()
        .into_iter()
        .find(|event| event.category == Category::Delivery)
        .expect("delivery");
    assert_eq!(delivery.payload["partial"], true);
    assert!(delivery.payload["verificationId"].is_null());

    // Every follow-up respects the 2 KiB cap the hook rule uses.
    let follow_ups = fixture
        .user_intents()
        .into_iter()
        .skip(1)
        .collect::<Vec<_>>();
    assert_eq!(follow_ups.len(), 3, "three follow-ups, then the turn ends");
    for intent in follow_ups {
        let blob = intent.payload["contentRef"]["digest"]
            .as_str()
            .map(|digest| fixture.store.get_blob(digest).expect("blob"))
            .map(|bytes| String::from_utf8(bytes).expect("utf-8"))
            .expect("follow-up content");
        assert!(
            blob.chars().count() <= 2 * 1024,
            "the feedback is bounded: {} characters",
            blob.chars().count()
        );
        assert!(blob.contains("checks that did not pass"), "{blob}");
    }
    assert_contracts_hold(&fixture);
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// Turns that must not get a follow-up
// ---------------------------------------------------------------------------

/// A cancel that lands during verification settles as cancelled: the user stopped the
/// turn, and a follow-up would put the model back to work on it.
#[tokio::test(flavor = "multi_thread")]
async fn a_cancelled_turn_is_never_continued() {
    let layout = Layout::new("cancelled");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "a draft")]),
        ScriptedTurn::text("the report is written"),
    ]);
    let fixture = Fixture::new(layout, script);
    let cancel = CancelToken::new();
    fixture.verifier.cancel_on_every_run(cancel.clone());
    let report = fixture
        .runner(|_| {})
        .run_turn(
            fixture.request("write the report", Some("the final version")),
            fixture.control(cancel, ApprovalDecision::Allow),
        )
        .await
        .expect("the turn ends");

    assert_eq!(
        report.terminal_state,
        TerminalState::Cancelled,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.reason_codes[0].code, "user_cancelled");
    assert_eq!(report.exit_code, 4);
    assert_eq!(report.model_calls, 2, "no model request after the cancel");
    assert_eq!(fixture.verifier.runs(), 1);
    assert_eq!(
        fixture.user_intents().len(),
        1,
        "a cancelled turn writes no follow-up"
    );
    fixture.cleanup();
}

#[cfg(windows)]
fn pid_running(pid: u32) -> bool {
    let filter = format!("PID eq {pid}");
    let out = std::process::Command::new("tasklist")
        .args(["/FI", filter.as_str(), "/FO", "CSV", "/NH"])
        .output()
        .expect("tasklist runs");
    String::from_utf8_lossy(&out.stdout).contains(&format!("\"{pid}\","))
}

#[cfg(unix)]
fn pid_running(pid: u32) -> bool {
    std::process::Command::new("kill")
        .args(["-0", &pid.to_string()])
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .status()
        .map(|status| status.success())
        .unwrap_or(false)
}

/// External Stop while a verification parent and its child are both running (and the
/// child holds stdout): the turn must settle cancelled within a wide bound far below
/// the verifier's own deadline, after killing and reaping the tree, with no verification
/// evidence and no further model call.
#[tokio::test(flavor = "multi_thread")]
async fn an_external_stop_interrupts_a_running_verification_process_tree() {
    const VERIFIER_TIMEOUT_MS: u64 = 12_000;
    let layout = Layout::new("external-stop-tree");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "a draft")]),
        ScriptedTurn::text("the report is written"),
    ]);
    let mut fixture = Fixture::new(layout, script);
    fixture.verifier = Arc::new(RecordingVerifier {
        inner: ProcessVerifier::with_timeout_ms(VERIFIER_TIMEOUT_MS),
        runs: AtomicU64::new(0),
        attempts: Mutex::new(Vec::new()),
        cancel_on_run: Mutex::new(None),
    });

    let marker = fixture.layout.workspace.join("tree-pids.txt");
    let script_path = fixture.layout.workspace.join("tree_sleep.py");
    std::fs::write(
        &script_path,
        "import os, subprocess, sys, time\n\
         child = subprocess.Popen([sys.executable, '-B', '-c', 'import time; time.sleep(60)'])\n\
         with open(sys.argv[1], 'w', encoding='utf-8') as f:\n\
         \x20   f.write(f'{os.getpid()},{child.pid}\\n')\n\
         time.sleep(60)\n",
    )
    .expect("tree script");
    let verification = json!({
        "command": ["python", "-B", display(&script_path), display(&marker)],
        "cwd": display(&fixture.layout.workspace),
        "expectExitCode": 0,
    });
    let request = fixture.request_with("write the report", Some(verification));
    let cancel = CancelToken::new();
    let control = fixture.control(cancel.clone(), ApprovalDecision::Allow);
    let runner = fixture.runner(|_| {});

    let stopper_marker = marker.clone();
    let stopper = tokio::spawn(async move {
        let mut pids = None;
        for _ in 0..500 {
            if let Ok(text) = std::fs::read_to_string(&stopper_marker) {
                let parts: Vec<&str> = text.trim().split(',').collect();
                if parts.len() == 2 {
                    if let (Ok(parent), Ok(child)) =
                        (parts[0].parse::<u32>(), parts[1].parse::<u32>())
                    {
                        pids = Some((parent, child));
                        break;
                    }
                }
            }
            tokio::time::sleep(std::time::Duration::from_millis(20)).await;
        }
        let (parent_pid, child_pid) = pids.expect("the verification tree wrote its pid marker");
        assert!(
            pid_running(parent_pid),
            "parent pid {parent_pid} is running"
        );
        assert!(pid_running(child_pid), "child pid {child_pid} is running");
        let stop_at = tokio::time::Instant::now();
        cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
        (stop_at, parent_pid, child_pid)
    });

    let run = runner.run_turn(request, control);
    let (turn_result, stopper_result) =
        tokio::time::timeout(std::time::Duration::from_secs(25), async {
            tokio::join!(run, stopper)
        })
        .await
        .expect("the turn must not hang past its verifier deadline after external Stop");
    let report = turn_result.expect("the turn settles");
    let (stop_at, parent_pid, child_pid) = stopper_result.expect("the stopper task joins");

    assert_eq!(
        report.terminal_state,
        TerminalState::Cancelled,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.reason_codes[0].code, "user_cancelled");
    assert_eq!(report.exit_code, 4);
    assert!(
        report.execution_quiescent,
        "quiescent is declared only after the verification tree was reaped: {report:?}"
    );
    assert_eq!(report.model_calls, 2, "no model request after Stop");
    assert_eq!(
        fixture.provider.requests().len(),
        2,
        "no extra provider request"
    );
    assert_eq!(fixture.verifier.runs(), 1, "no verification rework");
    assert_eq!(
        fixture.user_intents().len(),
        1,
        "a cancelled verification writes no rework follow-up"
    );
    assert!(
        fixture.evidence_events().is_empty(),
        "no pass/fail/inconclusive verification_evidence from the aborted run {:?}: {:?}",
        fixture.verifier.attempts(),
        fixture.evidence_events()
    );

    let elapsed_after_stop = stop_at.elapsed();
    assert!(
        elapsed_after_stop < std::time::Duration::from_secs(5),
        "Stop took {}ms to finish verification (limit 5000ms, verifier timeout {VERIFIER_TIMEOUT_MS}ms)",
        elapsed_after_stop.as_millis()
    );
    assert!(
        !pid_running(parent_pid),
        "verification parent pid {parent_pid} still running after cancel settled"
    );
    assert!(
        !pid_running(child_pid),
        "verification child pid {child_pid} still running after cancel settled"
    );

    fixture.cleanup();
}

/// Cancellation signalled on the turn token before the verifier's child is spawned
/// (here from inside the verifier wrapper, past `verify_and_record`'s early checks)
/// must not spawn the command or write a verdict.
#[tokio::test(flavor = "multi_thread")]
async fn a_verification_cancelled_at_start_spawns_nothing_and_writes_no_evidence() {
    let layout = Layout::new("cancelled-before-spawn");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "a draft")]),
        ScriptedTurn::text("the report is written"),
    ]);
    let fixture = Fixture::new(layout, script);
    let marker = fixture.layout.workspace.join("spawned.txt");
    let verification = json!({
        "command": [
            "python",
            "-B",
            "-c",
            "import sys; open(sys.argv[1], 'w', encoding='utf-8').write('ran')",
            display(&marker),
        ],
        "cwd": display(&fixture.layout.workspace),
        "expectExitCode": 0,
    });
    let request = fixture.request_with("write the report", Some(verification));
    let cancel = CancelToken::new();
    fixture.verifier.cancel_on_every_run(cancel.clone());

    let report = fixture
        .runner(|_| {})
        .run_turn(request, fixture.control(cancel, ApprovalDecision::Allow))
        .await
        .expect("the turn settles");

    assert_eq!(report.terminal_state, TerminalState::Cancelled);
    assert_eq!(report.reason_codes[0].code, "user_cancelled");
    assert_eq!(report.model_calls, 2, "no model request after the cancel");
    assert!(
        !marker.exists(),
        "an already-cancelled verification must not spawn its command"
    );
    assert!(
        fixture.evidence_events().is_empty(),
        "an already-cancelled verification must write no evidence: {:?}",
        fixture.evidence_events()
    );
    fixture.cleanup();
}

/// A turn at its ceiling keeps the budget terminal. The verdict it did not pass is on
/// the record, and no follow-up is written: there is no budget for another request.
#[tokio::test(flavor = "multi_thread")]
async fn a_turn_at_its_budget_is_never_continued() {
    let layout = Layout::new("budget");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "a draft")]),
        ScriptedTurn::text("the report is written"),
    ]);
    let fixture = Fixture::new(layout, script);
    let report = fixture
        .runner(|config| {
            // Two requests of 20 tokens each against a 25-token budget.
            config.budget.max_tokens = Some(25);
        })
        .run_turn(
            fixture.request("write the report", Some("the final version")),
            fixture.control(CancelToken::new(), ApprovalDecision::Allow),
        )
        .await
        .expect("the turn ends");

    assert_eq!(
        report.terminal_state,
        TerminalState::BudgetExhausted,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.reason_codes[0].code, "budget_tokens");
    assert_eq!(
        report.verification_id.as_deref(),
        Some("verification:t1"),
        "the budget terminal says a verification was tried and what it said"
    );
    let detail = reason_detail(&report);
    assert!(
        detail.contains("no further model request was made"),
        "{detail}"
    );
    assert_eq!(report.model_calls, 2, "{report:?}");
    assert_eq!(fixture.verifier.runs(), 1, "one run, not one per attempt");
    assert_eq!(
        fixture.user_intents().len(),
        1,
        "a budget terminal writes no follow-up"
    );
    fixture.cleanup();
}

/// A refused approval is an answer this turn already has. Handing the finding back
/// would ask the model to continue around it.
#[tokio::test(flavor = "multi_thread")]
async fn a_refused_approval_is_never_continued() {
    let layout = Layout::new("refused");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "a draft")]),
        ScriptedTurn::text("the report is written"),
    ]);
    let fixture = Fixture::new(layout, script);
    let report = fixture
        .runner(|_| {})
        .run_turn(
            fixture.request("write the report", Some("the final version")),
            fixture.control(CancelToken::new(), ApprovalDecision::Deny),
        )
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "verification_failed");
    let detail = reason_detail(&report);
    assert!(
        detail.contains("no follow-up was issued") && detail.contains("a human answered"),
        "the terminal must say why the model was not asked again: {detail}"
    );
    assert_eq!(report.model_calls, 2, "no request after the refusal");
    assert_eq!(fixture.verifier.runs(), 1);
    assert_eq!(fixture.user_intents().len(), 1);
    assert!(!fixture.layout.file.exists(), "the refused write never ran");
    fixture.cleanup();
}

/// A tool whose outcome is unknown leaves the workspace in a state that must not be
/// built on: no follow-up, and the terminal says so.
struct UnknownOutcomeTool {
    path: PathBuf,
}

impl pet_kernel::ports::Tool for UnknownOutcomeTool {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "test.unknown".to_string(),
            implementation_version: "1".to_string(),
            effect_class: EffectClass::Write,
            risk_level: RiskLevel::Medium,
            read_only: false,
            concurrent_safe: false,
            timeout_ms: 1_000,
            max_output_bytes: 1_024,
            approval_requirement: ApprovalRequirement::None,
            description: "writes something, then loses track of whether it did".to_string(),
            parameters: json!({"type": "object"}),
        }
    }

    fn prepare(
        &self,
        _arguments: &Value,
        ctx: &pet_kernel::ports::ToolContext,
    ) -> Result<PreparedCall, ToolError> {
        Ok(PreparedCall {
            question: None,
            operation_id: ctx.identity.operation_id.clone().unwrap_or_default(),
            tool_name: "test.unknown".to_string(),
            tool_implementation_version: "1".to_string(),
            arguments: json!({}),
            arguments_digest: sha256_digest(b"{}"),
            target: pet_kernel::ToolTarget {
                target_kind: pet_kernel::TargetKind::File,
                normalized_target: Some(display(&self.path)),
                version_state: Some(pet_kernel::VersionState::Absent),
                target_version: Some(None),
            },
            observation: None,
            exec: None,
        })
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &pet_kernel::ports::ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        _prepared: &'a PreparedCall,
        _ctx: pet_kernel::ports::ToolContext,
        _cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            ToolExecution {
                outcome: pet_kernel::Outcome::OutcomeUnknown,
                summary: "the write may or may not have landed".to_string(),
                output: None,
                output_digest: None,
                exit_code: None,
                error_class: None,
                truncated: false,
                execution_quiescent: true,
                side_effect_started: true,
                details: None,
            }
        })
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn an_unknown_side_effect_is_never_continued() {
    let layout = Layout::new("unknown-effect");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "test.unknown".to_string(),
            arguments: json!({}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("the write is done"),
    ]);
    let file = layout.file.clone();
    let fixture =
        Fixture::new(layout, script).with_tool(Arc::new(UnknownOutcomeTool { path: file }));
    let report = fixture
        .runner(|_| {})
        .run_turn(
            fixture.request("write the report", Some("the final version")),
            fixture.control(CancelToken::new(), ApprovalDecision::Allow),
        )
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "verification_failed");
    let detail = reason_detail(&report);
    assert!(
        detail.contains("no follow-up was issued") && detail.contains("outcome is unknown"),
        "{detail}"
    );
    assert_eq!(report.model_calls, 2);
    assert_eq!(fixture.verifier.runs(), 1);
    assert_eq!(fixture.user_intents().len(), 1);
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// What the check said
// ---------------------------------------------------------------------------

/// The failure the tenth batch found: a check that fails and says exactly what is
/// missing, and a model that is told only `exit 1`. Here the same check runs, and the
/// next round's prompt carries the check's own words.
#[tokio::test(flavor = "multi_thread")]
async fn the_model_is_told_what_the_check_said() {
    let layout = Layout::new("check-says-why");
    let check = write_check_script(
        &layout.workspace,
        "check",
        &[
            "E: sections 1-4 missing; b2 FAIL".to_string(),
            "build b2: FAIL".to_string(),
        ],
        &[],
        1,
    );
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "a draft")]),
        ScriptedTurn::text("the report is written"),
    ]);
    let fixture = Fixture::new(layout, script);
    let report = fixture
        .runner(|_| {})
        .run_turn(
            fixture.request_with("write the report", Some(failing_check(&check))),
            fixture.control(CancelToken::new(), ApprovalDecision::Allow),
        )
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    let prompt = fixture.last_prompt();
    // Not just the status: the message, the section range and the failing build item.
    assert!(
        prompt.contains("E: sections 1-4 missing; b2 FAIL"),
        "the model was told a size, not the finding: {prompt}"
    );
    assert!(prompt.contains("build b2: FAIL"), "{prompt}");
    assert!(
        prompt.contains("captured stdout"),
        "the quote must name which stream it came from: {prompt}"
    );
    // The finding is not the byte count: the size line may sit beside the quote, but it
    // cannot be all the model gets — asserted by the two lines above it.
    assert!(
        prompt.contains("exit 1"),
        "the exit status is still stated: {prompt}"
    );

    // The record carries the same words, under the attempt that produced them.
    let evidence = fixture.evidence_events();
    assert_eq!(evidence.len(), 4, "one per attempt");
    let first_id = evidence[0].payload["verificationResultDigest"]
        .as_str()
        .expect("digest")
        .to_string();
    let result = fixture.blob_json(&first_id);
    let summary = result["evidence"][0]["summary"]
        .as_str()
        .expect("the command evidence carries a summary");
    assert!(summary.contains("sections 1-4 missing"), "{summary}");
    assert_eq!(
        evidence[0].payload["verificationId"], "verification:t1",
        "the first attempt keeps its own id"
    );
    assert_eq!(
        evidence[1].payload["verificationId"], "verification:t1-attempt-2",
        "and the second one its own"
    );

    // The follow-up stayed inside the 2 KiB budget the hook rule allows.
    for intent in fixture.user_intents().into_iter().skip(1) {
        let blob = intent.payload["contentRef"]["digest"]
            .as_str()
            .map(|digest| fixture.store.get_blob(digest).expect("blob"))
            .map(|bytes| String::from_utf8(bytes).expect("utf-8"))
            .expect("follow-up content");
        assert!(
            blob.chars().count() <= 2 * 1024,
            "{} characters of feedback",
            blob.chars().count()
        );
        assert!(blob.contains("sections 1-4 missing"), "{blob}");
    }
    assert_contracts_hold(&fixture);
    fixture.cleanup();
}

/// The shape the field reported: a check that reports one block per document, the passing
/// document first and long enough to fill the whole quote budget, the two failing ones
/// last. The quote used to be the head of the capture, so the model was told that `B`
/// passed and nothing at all about `E` or `C`.
#[tokio::test(flavor = "multi_thread")]
async fn the_failing_documents_are_quoted_from_behind_a_long_passing_block() {
    let layout = Layout::new("check-passing-head");
    let mut lines: Vec<String> = Vec::new();
    for index in 0..34 {
        lines.push(format!("B report {index}: section {index} PASS"));
    }
    lines.push("E: sections 1-4 missing; b2 FAIL".to_string());
    lines.push("C: citation 7 FAILED: source not answered".to_string());
    let passing: usize = lines[..34]
        .iter()
        .map(|line| line.chars().count() + 1)
        .sum();
    assert!(
        passing > 900,
        "the test is only about this bug if the passing block exceeds the quote budget: {passing}"
    );
    assert!(
        passing < 1_200,
        "and E and C must still be inside the verifier's own capture: {passing}"
    );
    let check = write_check_script(&layout.workspace, "check", &lines, &[], 1);
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "a draft")]),
        ScriptedTurn::text("the report is written"),
    ]);
    let fixture = Fixture::new(layout, script);
    let report = fixture
        .runner(|_| {})
        .run_turn(
            fixture.request_with("write the report", Some(failing_check(&check))),
            fixture.control(CancelToken::new(), ApprovalDecision::Allow),
        )
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    let prompt = fixture.last_prompt();
    // The two failing documents, in the model's own prompt.
    assert!(
        prompt.contains("E: sections 1-4 missing; b2 FAIL"),
        "the failing document behind the passing block never reached the model: {prompt}"
    );
    assert!(
        prompt.contains("C: citation 7 FAILED"),
        "the second failing document never reached the model: {prompt}"
    );
    // The passing lines are still there, filling what the failing ones leave — this is
    // not a filter that throws the log away.
    assert!(
        prompt.contains("B report 0: section 0 PASS"),
        "the passing block is still quoted with the budget it leaves: {prompt}"
    );
    assert!(
        prompt.contains("lines left out"),
        "the model is told where the quote was trimmed: {prompt}"
    );

    // Still inside the 2 KiB the hook rule allows, per follow-up.
    for intent in fixture.user_intents().into_iter().skip(1) {
        let blob = intent.payload["contentRef"]["digest"]
            .as_str()
            .map(|digest| fixture.store.get_blob(digest).expect("blob"))
            .map(|bytes| String::from_utf8(bytes).expect("utf-8"))
            .expect("follow-up content");
        assert!(
            blob.chars().count() <= 2 * 1024,
            "{} characters of feedback",
            blob.chars().count()
        );
    }
    assert_contracts_hold(&fixture);
    fixture.cleanup();
}

/// A check that says far too much is still a check whose head is the finding, and a
/// check that prints a credential must not put it into the turn.
#[tokio::test(flavor = "multi_thread")]
async fn an_oversized_finding_keeps_its_head_and_never_echoes_a_credential() {
    let layout = Layout::new("check-long");
    let mut lines = vec![
        "E: sections 1-4 missing; b2 FAIL".to_string(),
        "OPENAI_API_KEY=sk-live-abcdef0123456789".to_string(),
        "Authorization: Bearer abcdef0123456789abcdef".to_string(),
        "GH_TOKEN=ghp_0123456789abcdef".to_string(),
    ];
    for index in 0..400 {
        lines.push(format!("filler line {index} of a very long build log"));
    }
    let check = write_check_script(&layout.workspace, "check", &lines, &[], 1);
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "a draft")]),
        ScriptedTurn::text("the report is written"),
    ]);
    let fixture = Fixture::new(layout, script);
    let report = fixture
        .runner(|_| {})
        .run_turn(
            fixture.request_with("write the report", Some(failing_check(&check))),
            fixture.control(CancelToken::new(), ApprovalDecision::Allow),
        )
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    let prompt = fixture.last_prompt();
    assert!(
        prompt.contains("sections 1-4 missing"),
        "the head of the output is the finding: {}",
        &prompt[..prompt.len().min(1200)]
    );
    assert!(
        prompt.contains("the rest was cut here"),
        "the model is told the quote was cut: {prompt}"
    );
    // No credential-shaped string survives anywhere the model can see...
    for secret in [
        "sk-live-abcdef0123456789",
        "abcdef0123456789abcdef",
        "ghp_0123456789abcdef",
    ] {
        assert!(!prompt.contains(secret), "{secret} reached the prompt");
    }
    // ...nor anywhere the record keeps.
    for event in fixture.evidence_events() {
        let digest = event.payload["verificationResultDigest"]
            .as_str()
            .expect("digest");
        let record = fixture.blob_json(digest).to_string();
        for secret in [
            "sk-live-abcdef0123456789",
            "abcdef0123456789abcdef",
            "ghp_0123456789abcdef",
        ] {
            assert!(!record.contains(secret), "{secret} reached the evidence");
        }
    }
    assert!(
        prompt.contains("credential-shaped text redacted") || prompt.contains("<redacted>"),
        "the record says what it redacted: {prompt}"
    );

    // Every follow-up is still inside the 2 KiB budget, and every record inside the
    // contract's own size ceiling.
    for intent in fixture.user_intents().into_iter().skip(1) {
        let blob = intent.payload["contentRef"]["digest"]
            .as_str()
            .map(|digest| fixture.store.get_blob(digest).expect("blob"))
            .map(|bytes| String::from_utf8(bytes).expect("utf-8"))
            .expect("follow-up content");
        assert!(
            blob.chars().count() <= 2 * 1024,
            "{} characters of feedback",
            blob.chars().count()
        );
    }
    assert_contracts_hold(&fixture);
    fixture.cleanup();
}

/// Plenty of toolchains write their diagnostics to stderr and nothing to stdout. The
/// rule is stdout first, stderr when stdout is empty — not "whatever is convenient".
#[tokio::test(flavor = "multi_thread")]
async fn a_check_that_only_speaks_on_stderr_is_quoted_from_stderr() {
    let layout = Layout::new("check-stderr");
    let check = write_check_script(
        &layout.workspace,
        "check",
        &[],
        &["E: sections 1-4 missing; b2 FAIL".to_string()],
        1,
    );
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "a draft")]),
        ScriptedTurn::text("the report is written"),
    ]);
    let fixture = Fixture::new(layout, script);
    let report = fixture
        .runner(|_| {})
        .run_turn(
            fixture.request_with("write the report", Some(failing_check(&check))),
            fixture.control(CancelToken::new(), ApprovalDecision::Allow),
        )
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    let prompt = fixture.last_prompt();
    assert!(
        prompt.contains("E: sections 1-4 missing; b2 FAIL"),
        "{prompt}"
    );
    assert!(prompt.contains("captured stderr"), "{prompt}");
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// Unchanged behaviour
// ---------------------------------------------------------------------------

/// No spec, no verdict, no completion — and no follow-up: there is nothing to hand
/// back, because no check was ever declared.
///
/// **Policy change (W30-N07).** This used to end `verification_failed`, the code the
/// contract reserves for "a check ran and rejected the work"; D4.5-A8 moved it to
/// `verification_inconclusive`, and the fifth state followed: a turn nothing judged has not
/// failed, so it ends `delivered_unverified · delivered_without_criteria` with the answer
/// delivered and a pending item naming the missing criterion. What stays unchanged is the
/// half this test was written for: no verdict, no completion, no follow-up, and no verifier
/// run. The full shape is pinned in `verification_inconclusive.rs`.
#[tokio::test(flavor = "multi_thread")]
async fn a_turn_without_a_spec_is_unchanged() {
    let layout = Layout::new("no-spec");
    let script = Script::new(vec![ScriptedTurn::text("I am sure it is done")]);
    let fixture = Fixture::new(layout, script);
    let report = fixture
        .runner(|_| {})
        .run_turn(
            fixture.request("say you are done", None),
            fixture.control(CancelToken::new(), ApprovalDecision::Allow),
        )
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(report.reason_codes[0].code, "delivered_without_criteria");
    assert_eq!(
        report.exit_code, 5,
        "not completed, and not the failure code"
    );
    assert_eq!(report.verification_id, None);
    assert_eq!(report.verification_verdict, None);
    assert_eq!(report.model_calls, 1);
    assert_eq!(fixture.verifier.runs(), 0);
    assert!(fixture.evidence_events().is_empty());
    assert_eq!(fixture.user_intents().len(), 1);
    let detail = reason_detail(&report);
    assert!(
        detail.contains("no verification spec"),
        "the detail names the judgement that was never available: {detail}"
    );
    fixture.cleanup();
}

/// The pass on the first answer stays free: one model turn, one request, one
/// verification run, one delivery. A follow-up mechanism that cost a request on the
/// happy path would be a regression, not a fix.
#[tokio::test(flavor = "multi_thread")]
async fn a_first_time_pass_costs_no_extra_call() {
    let layout = Layout::new("first-time-pass");
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "the final version")]),
        ScriptedTurn::text("the report is written"),
    ]);
    let fixture = Fixture::new(layout, script);
    let report = fixture
        .runner(|_| {})
        .run_turn(
            fixture.request("write the report", Some("the final version")),
            fixture.control(CancelToken::new(), ApprovalDecision::Allow),
        )
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::Completed);
    assert_eq!(report.model_calls, 2, "{report:?}");
    assert_eq!(fixture.provider.call_count(), 2);
    assert_eq!(fixture.verifier.runs(), 1);
    assert_eq!(
        report.verification_id.as_deref(),
        Some("verification:t1"),
        "the single attempt keeps the id every reader already uses"
    );
    assert_eq!(fixture.user_intents().len(), 1);
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// The capture behind the quote
// ---------------------------------------------------------------------------

/// A check whose passing block is longer than the verifier's own capture, with the
/// failing documents behind it. The quote was fixed to choose by content, but the
/// capture feeding it was still a plain head — so a long enough passing block pushed
/// `E` and `C` out of the record before the quote ever saw them, and the model was told
/// that `B` passed and nothing else.
#[tokio::test(flavor = "multi_thread")]
async fn the_failing_documents_survive_a_capture_longer_than_its_head() {
    let layout = Layout::new("check-capture-window");
    let mut lines: Vec<String> = (0..50)
        .map(|index| format!("B report {index}: section {index} PASS"))
        .collect();
    let passing: usize = lines.iter().map(|line| line.chars().count() + 1).sum();
    assert!(
        passing > 1_200,
        "the test is only about this bug if the passing block alone exceeds the capture: {passing}"
    );
    lines.push("E: sections 1-4 missing; b2 FAIL".to_string());
    lines.push("C: citation 7 FAILED: source not answered".to_string());
    let check = write_check_script(&layout.workspace, "check", &lines, &[], 1);
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "a draft")]),
        ScriptedTurn::text("the report is written"),
    ]);
    let fixture = Fixture::new(layout, script);
    let report = fixture
        .runner(|_| {})
        .run_turn(
            fixture.request_with("write the report", Some(failing_check(&check))),
            fixture.control(CancelToken::new(), ApprovalDecision::Allow),
        )
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::Failed);

    // The record the verifier wrote: both failing documents are inside the capture.
    let digest = fixture.evidence_events()[0].payload["verificationResultDigest"]
        .as_str()
        .expect("digest")
        .to_string();
    let result = fixture.blob_json(&digest);
    let summary = result["evidence"][0]["summary"]
        .as_str()
        .expect("summary")
        .to_string();
    assert!(
        summary.contains("E: sections 1-4 missing; b2 FAIL"),
        "the capture dropped the failing document behind the passing block: {summary}"
    );
    assert!(
        summary.contains("C: citation 7 FAILED"),
        "the capture dropped the second failing document: {summary}"
    );

    // And the model's own prompt, which is the only thing that can fix the work.
    let prompt = fixture.last_prompt();
    assert!(
        prompt.contains("E: sections 1-4 missing; b2 FAIL"),
        "the failing document never reached the model: {prompt}"
    );
    assert!(
        prompt.contains("C: citation 7 FAILED"),
        "the second failing document never reached the model: {prompt}"
    );
    assert!(
        prompt.contains("B report 0: section 0 PASS"),
        "the passing lines still fill what the failing ones leave: {prompt}"
    );
    assert!(
        prompt.contains("lines left out"),
        "the model is told where the capture was trimmed: {prompt}"
    );
    assert_contracts_hold(&fixture);
    fixture.cleanup();
}

/// A check is not a place to read the harness's credentials from. Everything spelled
/// like a credential is removed from the child's environment — the product's own key, the
/// providers' keys, and whatever the operator named (`--api-key-env MY_OWN_SECRET` is a
/// supported choice) — so a check that prints them finds nothing, and the finding that
/// comes back says so, in the record and in the prompt, instead of carrying a value into
/// the next turn. A name outside the shared `exec.run` allow-list is dropped too, just as
/// the tool child drops it.
#[tokio::test(flavor = "multi_thread")]
async fn a_check_cannot_read_a_product_or_provider_key() {
    // No credential prefix in any value: what is being tested is the hand-over, not the
    // redactor's opinion of the string. One value per variable, so a leak names the
    // variable it came from.
    let secrets = [
        ("DSH_PET_HARNESS_API_KEY", "not-a-key-just-a-test-value-11"),
        ("OPENAI_API_KEY", "not-a-key-just-a-test-value-12"),
        ("ANTHROPIC_API_KEY", "not-a-key-just-a-test-value-13"),
        ("DEEPSEEK_API_KEY", "not-a-key-just-a-test-value-14"),
        // The names nobody can enumerate: the operator's own key variable (what
        // `--api-key-env MY_OWN_SECRET` would name) and a token that is not a provider
        // key at all.
        ("MY_OWN_SECRET", "not-a-key-just-a-test-value-15"),
        ("MY_TOKEN", "not-a-key-just-a-test-value-16"),
    ];
    // Not a credential by shape: a check that legitimately uses it keeps it.
    let allowed = "APIKEY";
    let allowed_value = "public-and-harmless";
    let mut names: Vec<&str> = secrets.iter().map(|(name, _)| *name).collect();
    names.push(allowed);
    let saved: Vec<(String, Option<std::ffi::OsString>)> = names
        .iter()
        .map(|name| (name.to_string(), std::env::var_os(name)))
        .collect();
    for (name, value) in secrets {
        std::env::set_var(name, value);
    }
    std::env::set_var(allowed, allowed_value);

    let layout = Layout::new("check-env");
    let check = write_probe_script(&layout.workspace, "probe", &names);
    let script = Script::new(vec![
        ScriptedTurn::tool_use(vec![write_call(&layout.file, "a draft")]),
        ScriptedTurn::text("the report is written"),
    ]);
    let fixture = Fixture::new(layout, script);
    let report = fixture
        .runner(|_| {})
        .run_turn(
            fixture.request_with("write the report", Some(failing_check(&check))),
            fixture.control(CancelToken::new(), ApprovalDecision::Allow),
        )
        .await
        .expect("the turn ends");

    let prompt = fixture.last_prompt();
    let record_text = fixture
        .evidence_events()
        .iter()
        .filter_map(|event| event.payload["verificationResultDigest"].as_str())
        .map(|digest| fixture.blob_json(digest).to_string())
        .collect::<Vec<_>>()
        .join("\n");
    let follow_up_text = fixture
        .user_intents()
        .into_iter()
        .skip(1)
        .filter_map(|intent| {
            intent.payload["contentRef"]["digest"]
                .as_str()
                .map(str::to_string)
        })
        .filter_map(|digest| fixture.store.get_blob(&digest).ok())
        .map(|bytes| String::from_utf8_lossy(&bytes).into_owned())
        .collect::<Vec<_>>()
        .join("\n");

    // The check ran: its own report of what it could see is the finding.
    assert!(
        prompt.contains("check ran"),
        "the command's own output must still reach the model: {prompt}"
    );
    let prompt_tokens: Vec<String> = prompt
        .split_whitespace()
        .map(|token| token.trim_end_matches([';', ',', '.']).to_string())
        .collect();
    for (variable, _) in secrets {
        assert!(
            prompt_tokens
                .iter()
                .any(|token| token == &format!("UNSEEN:{variable}")),
            "the model was told {variable} was visible to the check: {prompt}"
        );
    }
    assert!(
        prompt_tokens
            .iter()
            .any(|token| token == &format!("UNSEEN:{allowed}")),
        "a name outside the shared allow-list must be dropped, not inherited: {prompt}"
    );
    assert!(
        !prompt_tokens
            .iter()
            .any(|token| token == &format!("SEEN:{allowed}")),
        "a name outside the shared allow-list was reported seen: {prompt}"
    );
    // Nothing the turn wrote carries any of the values.
    for (variable, value) in secrets
        .iter()
        .chain(std::iter::once(&(allowed, allowed_value)))
    {
        for (label, text) in [
            ("the model prompt", &prompt),
            ("the verification record", &record_text),
            ("the follow-up content", &follow_up_text),
        ] {
            assert!(
                !text.contains(value),
                "{label} carries the value of {variable}: {text}"
            );
        }
    }

    for (name, value) in saved {
        match value {
            Some(value) => std::env::set_var(&name, value),
            None => std::env::remove_var(&name),
        }
    }
    let _ = report;
    assert_contracts_hold(&fixture);
    fixture.cleanup();
}

/// A check that prints, for each variable, whether it could see it — the shape a check
/// takes when it reports what its environment handed it.
fn write_probe_script(workspace: &Path, name: &str, variables: &[&str]) -> PathBuf {
    if cfg!(windows) {
        let path = workspace.join(format!("{name}.bat"));
        let mut body = String::from("@echo off\r\necho check ran\r\n");
        for variable in variables {
            body.push_str(&format!(
                "if defined {variable} (echo SEEN:{variable}) else (echo UNSEEN:{variable})\r\n"
            ));
        }
        body.push_str("exit /b 1\r\n");
        std::fs::write(&path, body).expect("probe script");
        path
    } else {
        let path = workspace.join(format!("{name}.sh"));
        let mut body = String::from("#!/bin/sh\necho 'check ran'\n");
        for variable in variables {
            body.push_str(&format!(
                "if [ -n \"${{{variable}+x}}\" ]; then echo 'SEEN:{variable}'; else echo 'UNSEEN:{variable}'; fi\n"
            ));
        }
        body.push_str("exit 1\n");
        std::fs::write(&path, body).expect("probe script");
        path
    }
}
