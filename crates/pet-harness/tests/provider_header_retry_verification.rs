//! A header-stage provider disconnect settles through the declared verifier once.
//!
//! Real run-04 evidence: the model had been told attempt 1 of the external check
//! failed and fixed the artifact; the next POST failed while waiting for response
//! headers ("error sending request"). A header-stage send failure is a transport
//! condition: the provider retries it under the retry policy and reports the failure
//! once those attempts are exhausted. The terminal settlement calls the same
//! independent verifier once on the artifacts as they stand: a verified result
//! completes with a local settlement note as the durable answer, while a failed,
//! inconclusive/timed-out, untrusted or unavailable verdict keeps `provider_error`
//! and fails. Run-06 (artifacts still failing) must stay failed. No spec and
//! artifacts-only mode are not explicit command criteria and stay on the ordinary
//! failure path.
//!
//! This runs against a real loopback endpoint, a real store, real tools and the real
//! process verifier.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::{Category, TerminalState, Verdict, VerifierIndependence};
use pet_kernel::ports::{
    BoxFut, ModelLimits, PermissionMode, Provider, VerificationOutcome, Verifier, VerifyContext,
    VerifyMode, VerifySpec,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::openai::{OpenAiCompatConfig, OpenAiCompatProvider};
use pet_store::{Store, StoreOptions};

// ---------------------------------------------------------------------------
// Loopback endpoint: real HTTP over 127.0.0.1, answers from a script.
// ---------------------------------------------------------------------------

#[derive(Clone)]
enum Reply {
    Stream(String),
    Status(u16),
    /// Read the request and close without writing a single response byte.
    CloseBeforeHeaders,
}

struct Wire {
    base_url: String,
    requests: Arc<AtomicU64>,
}

impl Wire {
    async fn start(replies: Vec<Reply>) -> Wire {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("local address");
        let requests = Arc::new(AtomicU64::new(0));
        let counter = Arc::clone(&requests);
        let queue = Arc::new(Mutex::new(replies));
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                counter.fetch_add(1, Ordering::SeqCst);
                let reply = {
                    let mut queue = queue.lock().expect("reply queue");
                    if queue.len() > 1 {
                        queue.remove(0)
                    } else {
                        queue
                            .first()
                            .cloned()
                            .expect("the script states at least one reply")
                    }
                };
                tokio::spawn(serve(stream, reply));
            }
        });
        Wire {
            base_url: format!("http://{address}"),
            requests,
        }
    }

    fn requests(&self) -> u64 {
        self.requests.load(Ordering::SeqCst)
    }

    fn provider(&self) -> Arc<dyn Provider> {
        let limits = ModelLimits::declared(131_072, 8_192).expect("declared limits");
        let config = OpenAiCompatConfig::new(&self.base_url, "loopback-model", limits);
        Arc::new(
            OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider"),
        )
    }
}

async fn serve(mut stream: TcpStream, reply: Reply) {
    let mut buffer = Vec::new();
    let mut chunk = [0u8; 1_024];
    let head_end = loop {
        match stream.read(&mut chunk).await {
            Ok(0) | Err(_) => return,
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
        if let Some(at) = find(&buffer, b"\r\n\r\n") {
            break at + 4;
        }
        if buffer.len() > 64 * 1_024 {
            return;
        }
    };
    let head = String::from_utf8_lossy(&buffer[..head_end]).to_ascii_lowercase();
    let declared: usize = head
        .lines()
        .find_map(|line| line.strip_prefix("content-length:"))
        .and_then(|value| value.trim().parse().ok())
        .unwrap_or(0);
    while buffer.len() < head_end + declared {
        match stream.read(&mut chunk).await {
            Ok(0) | Err(_) => break,
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
    }
    let response = match reply {
        Reply::CloseBeforeHeaders => return,
        Reply::Status(code) => format!(
            "HTTP/1.1 {code} Error\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        ),
        Reply::Stream(body) => format!(
            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        ),
    };
    let _ = stream.write_all(response.as_bytes()).await;
    let _ = stream.flush().await;
    let _ = stream.shutdown().await;
}

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack
        .windows(needle.len())
        .position(|window| window == needle)
}

fn sse(value: &Value) -> String {
    format!("data: {value}\n\n")
}

fn final_text_body(text: &str) -> String {
    text_body(text, "stop")
}

fn text_body(text: &str, finish_reason: &str) -> String {
    let chunk = json!({
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "content": text},
            "finish_reason": finish_reason,
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
    });
    let mut body = sse(&chunk);
    body.push_str("data: [DONE]\n\n");
    body
}

fn tool_call_body(path: &str, content: &str) -> String {
    let arguments = json!({"path": path, "content": content}).to_string();
    let call = json!({
        "id": "chatcmpl-2",
        "object": "chat.completion.chunk",
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "tool_calls": [{
                "index": 0,
                "id": "call_1",
                "type": "function",
                "function": {"name": "fs_write", "arguments": arguments},
            }]},
        }],
    });
    let finish = json!({
        "id": "chatcmpl-2",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
    });
    let mut body = sse(&call);
    body.push_str(&sse(&finish));
    body.push_str("data: [DONE]\n\n");
    body
}

// ---------------------------------------------------------------------------
// Turn fixture: real store, real tools, real workspace, real process verifier.
// ---------------------------------------------------------------------------

struct Turn {
    root: PathBuf,
    workspace: PathBuf,
    file: PathBuf,
    store: Store,
    identity: Identity,
    submission: String,
    payload: Value,
    verification: Option<VerifySpec>,
}

struct Layout {
    root: PathBuf,
    workspace: PathBuf,
    file: PathBuf,
    store: Store,
}

fn layout(label: &str) -> Layout {
    let root = std::env::temp_dir().join(format!(
        "pet-header-retry-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let file = workspace.join("report.txt");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:header-retry",
        1,
    ))
    .expect("store opens");
    Layout {
        root,
        workspace,
        file,
        store,
    }
}

fn command_spec(layout: &Layout, expected_content: &str) -> VerifySpec {
    VerifySpec {
        mode: VerifyMode::Command,
        command: vec![
            "cmd".to_string(),
            "/c".to_string(),
            "type".to_string(),
            pet_kernel::paths::native_path(&pet_kernel::paths::display_path(&layout.file)),
        ],
        cwd: layout.workspace.clone(),
        expect_exit_code: 0,
        expect_file: Some(layout.file.clone()),
        expect_digest: Some(sha256_digest(expected_content.as_bytes())),
        artifacts: Vec::new(),
    }
}

fn turn_from(label: &str, expected_content: Option<&str>, artifacts_only: bool) -> Turn {
    let layout = layout(label);
    let verification = match (expected_content, artifacts_only) {
        (_, true) => Some(VerifySpec {
            mode: VerifyMode::Artifacts,
            command: Vec::new(),
            cwd: layout.workspace.clone(),
            expect_exit_code: 0,
            expect_file: None,
            expect_digest: None,
            artifacts: Vec::new(),
        }),
        (Some(expected), false) => Some(command_spec(&layout, expected)),
        (None, false) => None,
    };
    let payload = match (&verification, artifacts_only) {
        (_, true) => json!({"text": "write the report", "verification": {"mode": "artifacts"}}),
        (Some(spec), false) => json!({
            "text": "write the report",
            "verification": {
                "command": spec.command,
                "cwd": pet_kernel::paths::display_path(&layout.workspace),
                "expectExitCode": 0,
                "expectFile": pet_kernel::paths::display_path(&layout.file),
                "expectDigest": sha256_digest(expected_content.unwrap().as_bytes()),
            }
        }),
        (None, false) => json!({"text": "write the report"}),
    };
    Turn {
        root: layout.root,
        workspace: layout.workspace,
        file: layout.file,
        store: layout.store,
        identity: Identity::new(
            "profile:test",
            "instance:header-retry",
            1,
            "backend:local-harness",
            "session:s1",
            "branch:b1",
        )
        .with_turn("turn:t1"),
        submission: "submission:sub1".to_string(),
        payload,
        verification,
    }
}

fn turn(label: &str, expected_content: &str) -> Turn {
    turn_from(label, Some(expected_content), false)
}

impl Turn {
    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }

    fn request(&self) -> TurnRequest {
        let dedup = DedupKey::from_identity(&self.identity, &self.submission);
        let receipt = match self
            .store
            .accept_submission(&dedup, &self.payload, "receipt:r1", None)
            .expect("accept")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        };
        TurnRequest {
            identity: self.identity.clone(),
            submission_id: self.submission.clone(),
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&self.payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: "write the report".to_string(),
            verification: self.verification.clone(),
            attachments: Vec::new(),
        }
    }

    fn control(&self, cancel: CancelToken) -> TurnControl {
        TurnControl {
            cancel,
            display: Arc::new(pet_loop::NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    fn runner(&self, provider: Arc<dyn Provider>) -> TurnRunner {
        self.runner_with_verifier(provider, Arc::new(ProcessVerifier::new()))
    }

    fn runner_with_verifier(
        &self,
        provider: Arc<dyn Provider>,
        verifier: Arc<dyn Verifier>,
    ) -> TurnRunner {
        let display = pet_kernel::paths::display_path(&self.workspace);
        let policy = PolicyConfig::for_workspace(&display, 1)
            .journal_root(&pet_kernel::paths::display_path(&self.root.join("store")));
        let config = LoopConfig {
            provider_id: provider.provider_id().to_string(),
            model_id: "loopback-model".to_string(),
            interactive: true,
            ui_available: true,
            mode: PermissionMode::Interactive,
            ..LoopConfig::default()
        };
        TurnRunner::new(
            self.store.clone(),
            provider,
            pet_tools::registry(&self.workspace),
            policy,
            verifier,
            config,
        )
    }

    fn verification_events(&self) -> usize {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
            .into_iter()
            .filter(|event| event.category == Category::VerificationEvidence)
            .count()
    }

    fn delivery(&self) -> Option<(Value, String)> {
        let events = self
            .store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events");
        let delivery = events
            .into_iter()
            .rev()
            .find(|event| event.category == Category::Delivery)?;
        let digest = delivery.payload["contentRef"]["digest"]
            .as_str()
            .expect("delivery content digest");
        let bytes = self.store.get_blob(digest).expect("delivery content blob");
        let text = String::from_utf8(bytes).expect("delivery utf8");
        Some((delivery.payload, text))
    }
}

fn wire_path(file: &Path) -> String {
    pet_kernel::paths::display_path(file)
}

struct StaticVerifier {
    outcome: VerificationOutcome,
}

impl StaticVerifier {
    fn new(verdict: Verdict, result: Value) -> StaticVerifier {
        StaticVerifier {
            outcome: VerificationOutcome {
                verdict,
                independence: VerifierIndependence::SeparateProcess,
                result,
                result_digest: sha256_digest(b"scripted-verifier"),
            },
        }
    }
}

impl Verifier for StaticVerifier {
    fn verify<'a>(
        &'a self,
        _context: VerifyContext,
    ) -> BoxFut<'a, Result<VerificationOutcome, String>> {
        let outcome = self.outcome.clone();
        Box::pin(async move { Ok(outcome) })
    }
}

struct UnavailableVerifier;

impl Verifier for UnavailableVerifier {
    fn verify<'a>(
        &'a self,
        _context: VerifyContext,
    ) -> BoxFut<'a, Result<VerificationOutcome, String>> {
        Box::pin(async move { Err("the configured verifier is not a trusted process".to_string()) })
    }
}

// ---------------------------------------------------------------------------
// run-04: the model fixed the artifact after attempt 1, then the next POST died
// at the header stage. The workspace satisfies the explicit criterion, so the
// terminal settlement runs the independent verifier once and completes on that
// verdict with a local settlement note as the durable answer. No POST is replayed.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_header_disconnect_after_artifacts_pass_completes_on_independent_verification() {
    let probe = turn("run04-verified", "final");
    let target = wire_path(&probe.file);
    let wire = Wire::start(vec![
        Reply::Stream(tool_call_body(&target, "draft")),
        Reply::Stream(final_text_body("draft written")),
        // After attempt 1 failed, the model rewrote the artifact to the expected content.
        Reply::Stream(tool_call_body(&target, "final")),
        // The next POST after that tool result dies before response headers on every
        // retry attempt (the last reply repeats until the provider gives up).
        Reply::CloseBeforeHeaders,
    ])
    .await;
    let runner = probe.runner(wire.provider());
    let report = runner
        .run_turn(probe.request(), probe.control(CancelToken::new()))
        .await
        .expect("the turn ends");

    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "verified artifacts complete after the provider header disconnect: {:?}",
        report.reason_codes
    );
    assert_eq!(report.reason_codes.len(), 1);
    assert_eq!(report.reason_codes[0].code, "completed_verified");
    let detail = report.reason_codes[0].detail.clone().unwrap_or_default();
    assert!(
        detail.contains("header stage") && detail.contains("Transport"),
        "the terminal still names the provider error instead of hiding it: {detail:?}"
    );
    assert!(
        detail.contains("verification"),
        "the terminal names the verdict that completed the turn: {detail:?}"
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    assert!(
        report.verification_id.is_some(),
        "the completing verification must be on record"
    );
    assert!(
        report.answer.contains("connection was interrupted")
            || report.answer.contains("connection interrupted"),
        "the durable answer must say the model connection was interrupted: {:?}",
        report.answer
    );
    assert!(
        report.answer.contains("independent verification") && report.answer.contains("local settlement"),
        "the durable answer must be an explicit local settlement note confirmed by the verifier: {:?}",
        report.answer
    );
    assert!(
        !report.answer.contains("replay") && report.answer.trim() != "final",
        "the durable answer is not fabricated model text: {:?}",
        report.answer
    );
    let (delivery, delivered_text) = probe.delivery().expect("durable delivery");
    assert_eq!(delivery["partial"], false);
    assert_eq!(delivered_text, report.answer);
    assert_eq!(
        delivery["verificationId"].as_str(),
        report.verification_id.as_deref()
    );
    assert_eq!(
        probe.verification_events(),
        2,
        "attempt 1 and the settlement verification"
    );
    assert_eq!(
        report.model_calls, 9,
        "three answered POSTs plus six attempts of the failing POST"
    );
    assert_eq!(
        wire.requests(),
        9,
        "three answered POSTs plus six attempts of the failing POST"
    );
    assert_eq!(
        std::fs::read_to_string(&probe.file).expect("report"),
        "final"
    );

    // Usage honesty: the header-failed POST is still a missing/failed request, not a
    // provider success. Only the three answered requests carry measured usage.
    assert!(!report.usage_complete);
    assert_eq!(report.usage_missing_requests.len(), 1);
    assert_eq!(report.usage_reserved_requests.len(), 1);
    assert_eq!(
        report.tokens_measured, 42,
        "3 answered requests x 14 tokens"
    );
    assert_eq!(report.request_usage.len(), 9);
    let failed_row = report.request_usage.last().expect("failed row");
    assert!(!failed_row.is_measured());
    assert!(failed_row.estimated.is_none());
    assert!(failed_row.reserved.is_some());
    assert_eq!(
        report
            .request_usage
            .iter()
            .filter(|row| row.is_measured())
            .count(),
        3,
        "the provider failure is never booked as a measured provider success"
    );

    probe.cleanup();
}

// ---------------------------------------------------------------------------
// run-06: the same header disconnect, but the artifacts still fail the explicit
// criterion. The settlement verifier runs once, records Failed, and the turn
// keeps provider_error and stays failed. No POST is replayed.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_header_send_failure_after_failed_verification_stays_failed_on_provider_error() {
    let probe = turn("run06-failed", "final");
    let target = wire_path(&probe.file);
    let wire = Wire::start(vec![
        Reply::Stream(tool_call_body(&target, "draft")),
        Reply::Stream(final_text_body("draft written")),
        // The model has already received the attempt-1 finding and is asking again;
        // every retry attempt dies before response headers.
        Reply::CloseBeforeHeaders,
    ])
    .await;
    let runner = probe.runner(wire.provider());
    let report = runner
        .run_turn(probe.request(), probe.control(CancelToken::new()))
        .await
        .expect("the turn ends");

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "the artifacts still fail their criterion: {:?}",
        report.reason_codes
    );
    assert!(
        report
            .reason_codes
            .iter()
            .any(|code| code.code == "verification_failed"),
        "the attempt-1 finding stays on the record: {:?}",
        report.reason_codes
    );
    let provider_error = report
        .reason_codes
        .iter()
        .find(|code| code.code == "provider_error")
        .unwrap_or_else(|| {
            panic!(
                "the terminal must keep provider_error: {:?}",
                report.reason_codes
            )
        });
    let detail = provider_error.detail.clone().unwrap_or_default();
    assert!(
        detail.contains("header stage") && detail.contains("Transport"),
        "the terminal names the header-stage Transport failure: {detail:?}"
    );
    assert!(
        detail.contains("verification") && detail.contains("Failed"),
        "the failed settlement verdict is named beside the provider error: {detail:?}"
    );
    assert!(
        report.verification_id.is_some(),
        "the settlement verification ran once and is on record"
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Failed));
    assert_eq!(
        probe.verification_events(),
        2,
        "attempt 1 and the one settlement verification (which failed)"
    );
    assert_eq!(
        std::fs::read_to_string(&probe.file).expect("report"),
        "draft",
        "the workspace still holds the draft the model never got to fix"
    );
    assert!(
        !report.answer.contains("local settlement") && report.answer != "final",
        "no settlement answer is invented for a failed turn: {:?}",
        report.answer
    );
    assert!(
        probe.delivery().is_none(),
        "a failed turn writes no completing delivery"
    );
    assert_eq!(
        wire.requests(),
        8,
        "two answered requests plus six attempts of the failing POST"
    );

    probe.cleanup();
}

// ---------------------------------------------------------------------------
// No explicit spec: the original provider_error failure is unchanged.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn isolated_review_retries_only_transient_failures_within_the_provider_limit() {
    use pet_harness::review::{review_turn, ReviewError, ReviewSubject, ReviewVerdict};
    use pet_providers::transport::{with_retry_waiter, RetryWaiter};

    let probe = turn_from("review-retry", None, false);
    let subject = ReviewSubject::new(probe.identity.clone(), &probe.workspace);
    let producer = Wire::start(vec![
        Reply::Stream(tool_call_body(&wire_path(&probe.file), "saved")),
        Reply::Stream(final_text_body("written")),
    ])
    .await;
    probe
        .runner(producer.provider())
        .run_turn(probe.request(), probe.control(CancelToken::new()))
        .await
        .unwrap();

    let pass = Reply::Stream(final_text_body(r#"{"verdict":"pass","findings":[]}"#));
    for (script, expected_requests, expected_error) in [
        (vec![pass.clone()], 1, None),
        (vec![Reply::Status(503), pass.clone()], 2, None),
        (vec![Reply::Status(503)], 6, Some("ServerError")),
        (vec![Reply::Status(400), pass], 1, Some("RequestRejected")),
    ] {
        let wire = Wire::start(script).await;
        let result = with_retry_waiter(
            RetryWaiter::new(|_| Box::pin(std::future::ready(()))),
            review_turn(&wire.provider(), &probe.store, &subject, CancelToken::new()),
        )
        .await;
        assert_eq!(wire.requests(), expected_requests);
        match expected_error {
            None => assert_eq!(result.unwrap().record.verdict, ReviewVerdict::Pass),
            Some(class) => assert!(
                matches!(result, Err(ReviewError::Provider(message)) if message.contains(class))
            ),
        }
    }
    probe.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn uncapped_length_continuation_retries_503_without_repeating_the_write() {
    let probe = turn_from("length-503", None, false);
    let wire = Wire::start(vec![
        Reply::Stream(tool_call_body(&wire_path(&probe.file), "saved")),
        Reply::Stream(text_body("first", "length")),
        Reply::Status(503),
        Reply::Stream(final_text_body("-last")),
    ])
    .await;
    let runner = probe.runner(wire.provider());
    assert_eq!(runner.request_limit(), None);
    let report = runner
        .run_turn(probe.request(), probe.control(CancelToken::new()))
        .await
        .unwrap();
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "first-last");
    assert_eq!(report.finalization_attempts, 1);
    assert_eq!(report.finalization_records.len(), 1);
    assert_eq!(wire.requests(), 4);
    assert_eq!(report.model_calls, 4);
    let rows = &report.request_usage;
    assert_eq!(rows.len(), 4);
    assert_eq!(rows[2].request_id, rows[3].request_id);
    assert_eq!((rows[2].attempt, rows[3].attempt), (1, 2));
    assert_eq!(report.tool_executions, 1);
    assert_eq!(std::fs::read_to_string(&probe.file).unwrap(), "saved");
    probe.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn empty_stream_after_write_recovers_without_verification_or_repeating_the_tool() {
    let probe = turn_from("empty-stream", None, false);
    let wire = Wire::start(vec![
        Reply::Stream(tool_call_body(&wire_path(&probe.file), "saved")),
        Reply::Stream(String::new()),
        Reply::Stream(final_text_body("recovered")),
    ])
    .await;
    let report = probe
        .runner(wire.provider())
        .run_turn(probe.request(), probe.control(CancelToken::new()))
        .await
        .expect("the turn ends");
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(report.answer, "recovered");
    assert_eq!(report.tool_executions, 1);
    assert_eq!(std::fs::read_to_string(&probe.file).unwrap(), "saved");
    assert_eq!(report.model_calls, 3);
    assert_eq!(wire.requests(), 3);
    assert_eq!(probe.verification_events(), 0);
    probe.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_header_disconnect_without_a_spec_keeps_the_original_failure() {
    let probe = turn_from("no-spec", None, false);
    let wire = Wire::start(vec![Reply::CloseBeforeHeaders]).await;
    let runner = probe.runner(wire.provider());
    let report = runner
        .run_turn(probe.request(), probe.control(CancelToken::new()))
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes.len(), 1);
    assert_eq!(report.reason_codes[0].code, "provider_error");
    let detail = report.reason_codes[0].detail.clone().unwrap_or_default();
    assert!(
        detail.contains("header stage") && detail.contains("Transport"),
        "{detail:?}"
    );
    assert_eq!(report.verification_id, None);
    assert_eq!(report.verification_verdict, None);
    assert_eq!(
        probe.verification_events(),
        0,
        "no criterion means no verifier run"
    );
    assert_eq!(
        wire.requests(),
        6,
        "one failed logical POST takes six attempts"
    );
    assert!(report.answer.is_empty());
    assert!(probe.delivery().is_none());

    probe.cleanup();
}

// ---------------------------------------------------------------------------
// Artifacts-only mode is not an explicit command criterion and must not rescue.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_header_disconnect_with_artifacts_only_spec_keeps_the_original_failure() {
    let probe = turn_from("artifacts-only", None, true);
    let target = wire_path(&probe.file);
    let wire = Wire::start(vec![
        Reply::Stream(tool_call_body(&target, "final")),
        Reply::CloseBeforeHeaders,
    ])
    .await;
    let runner = probe.runner(wire.provider());
    let report = runner
        .run_turn(probe.request(), probe.control(CancelToken::new()))
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "provider_error");
    let detail = report.reason_codes[0].detail.clone().unwrap_or_default();
    assert!(
        detail.contains("header stage") && detail.contains("Transport"),
        "{detail:?}"
    );
    assert_eq!(report.verification_id, None);
    assert_eq!(report.verification_verdict, None);
    assert_eq!(
        probe.verification_events(),
        0,
        "artifacts-only is not an explicit criterion"
    );
    assert_eq!(
        wire.requests(),
        7,
        "one answered POST plus six attempts of the failing POST"
    );
    assert_eq!(
        std::fs::read_to_string(&probe.file).expect("report"),
        "final"
    );

    probe.cleanup();
}

// ---------------------------------------------------------------------------
// A verifier whose own record is a self-report (not independent evidence) is
// not trusted to rescue the turn.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_self_reporting_untrusted_verifier_does_not_rescue_a_header_disconnect() {
    let probe = turn("untrusted", "final");
    let target = wire_path(&probe.file);
    let wire = Wire::start(vec![
        Reply::Stream(tool_call_body(&target, "final")),
        Reply::CloseBeforeHeaders,
    ])
    .await;
    let verifier = Arc::new(StaticVerifier::new(
        Verdict::Verified,
        json!({
            "verifier": {"independence": "self"},
            "evidence": [{"kind": "self_report", "independence": "self", "confirms": "pass"}],
            "selfReportUsedAsEvidence": true,
        }),
    ));
    let runner = probe.runner_with_verifier(wire.provider(), verifier);
    let report = runner
        .run_turn(probe.request(), probe.control(CancelToken::new()))
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    let provider_error = report
        .reason_codes
        .iter()
        .find(|code| code.code == "provider_error")
        .expect("provider_error stays on the failed terminal");
    let detail = provider_error.detail.clone().unwrap_or_default();
    assert!(
        detail.contains("header stage") && detail.contains("Transport"),
        "{detail:?}"
    );
    assert!(detail.contains("verification"), "{detail:?}");
    assert_eq!(report.verification_verdict, Some(Verdict::Failed));
    assert_eq!(
        wire.requests(),
        7,
        "one answered POST plus six attempts of the failing POST"
    );
    assert!(report.answer.is_empty());

    probe.cleanup();
}

// ---------------------------------------------------------------------------
// A self_report evidence item wearing independent metadata is still not evidence.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_self_report_evidence_kind_with_forged_independence_does_not_rescue() {
    let probe = turn("self-report-kind", "final");
    let target = wire_path(&probe.file);
    let wire = Wire::start(vec![
        Reply::Stream(tool_call_body(&target, "final")),
        Reply::CloseBeforeHeaders,
    ])
    .await;
    let verifier = Arc::new(StaticVerifier::new(
        Verdict::Verified,
        json!({
            "verifier": {"independence": "separate_process"},
            "evidence": [{
                "kind": "self_report",
                "independence": "separate_process",
                "confirms": "pass"
            }],
            "selfReportUsedAsEvidence": false,
        }),
    ));
    let runner = probe.runner_with_verifier(wire.provider(), verifier);
    let report = runner
        .run_turn(probe.request(), probe.control(CancelToken::new()))
        .await
        .expect("the turn ends");

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "kind=self_report cannot pass off as independent evidence: {:?}",
        report.reason_codes
    );
    let provider_error = report
        .reason_codes
        .iter()
        .find(|code| code.code == "provider_error")
        .expect("provider_error stays on the failed terminal");
    let detail = provider_error.detail.clone().unwrap_or_default();
    assert!(
        detail.contains("header stage") && detail.contains("Transport"),
        "{detail:?}"
    );
    assert!(detail.contains("verification"), "{detail:?}");
    assert_eq!(report.verification_verdict, Some(Verdict::Failed));
    assert_eq!(
        wire.requests(),
        7,
        "one answered POST plus six attempts of the failing POST"
    );
    assert!(report.answer.is_empty());

    probe.cleanup();
}

// ---------------------------------------------------------------------------
// V7: kind=human_attestation requires independence=human; a machine
// independence cannot stand in for a human attestation.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_human_attestation_with_machine_independence_does_not_rescue() {
    let probe = turn("human-attestation-machine", "final");
    let target = wire_path(&probe.file);
    let wire = Wire::start(vec![
        Reply::Stream(tool_call_body(&target, "final")),
        Reply::CloseBeforeHeaders,
    ])
    .await;
    let verifier = Arc::new(StaticVerifier::new(
        Verdict::Verified,
        json!({
            "verifier": {"independence": "separate_process"},
            "evidence": [{
                "kind": "human_attestation",
                "independence": "separate_process",
                "confirms": "pass"
            }],
            "selfReportUsedAsEvidence": false,
        }),
    ));
    let runner = probe.runner_with_verifier(wire.provider(), verifier);
    let report = runner
        .run_turn(probe.request(), probe.control(CancelToken::new()))
        .await
        .expect("the turn ends");

    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "V7: human_attestation requires human independence: {:?}",
        report.reason_codes
    );
    let provider_error = report
        .reason_codes
        .iter()
        .find(|code| code.code == "provider_error")
        .expect("provider_error stays on the failed terminal");
    let detail = provider_error.detail.clone().unwrap_or_default();
    assert!(
        detail.contains("header stage") && detail.contains("Transport"),
        "{detail:?}"
    );
    assert!(detail.contains("verification"), "{detail:?}");
    assert_eq!(report.verification_verdict, Some(Verdict::Failed));
    assert_eq!(
        wire.requests(),
        7,
        "one answered POST plus six attempts of the failing POST"
    );
    assert!(report.answer.is_empty());

    probe.cleanup();
}

// ---------------------------------------------------------------------------
// A verifier timeout (Inconclusive) does not rescue the turn.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_timed_out_verifier_does_not_rescue_a_header_disconnect() {
    let probe = turn("timeout", "final");
    let target = wire_path(&probe.file);
    let wire = Wire::start(vec![
        Reply::Stream(tool_call_body(&target, "final")),
        Reply::CloseBeforeHeaders,
    ])
    .await;
    let verifier = Arc::new(StaticVerifier::new(
        Verdict::Inconclusive,
        json!({
            "verifier": {"independence": "separate_process"},
            "evidence": [],
            "reasonCodes": [{
                "code": "verifier_timeout",
                "detail": "the verification command did not finish within its deadline",
            }],
        }),
    ));
    let runner = probe.runner_with_verifier(wire.provider(), verifier);
    let report = runner
        .run_turn(probe.request(), probe.control(CancelToken::new()))
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    let provider_error = report
        .reason_codes
        .iter()
        .find(|code| code.code == "provider_error")
        .expect("provider_error stays on the failed terminal");
    let detail = provider_error.detail.clone().unwrap_or_default();
    assert!(
        detail.contains("header stage") && detail.contains("Transport"),
        "{detail:?}"
    );
    assert!(
        detail.contains("Inconclusive") || detail.contains("verifier_timeout"),
        "the timeout verdict is on the record: {detail:?}"
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Inconclusive));
    assert_eq!(
        wire.requests(),
        7,
        "one answered POST plus six attempts of the failing POST"
    );
    assert!(report.answer.is_empty());

    probe.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn an_unavailable_verifier_does_not_rescue_a_header_disconnect() {
    let probe = turn("unavailable", "final");
    let target = wire_path(&probe.file);
    let wire = Wire::start(vec![
        Reply::Stream(tool_call_body(&target, "final")),
        Reply::CloseBeforeHeaders,
    ])
    .await;
    let runner = probe.runner_with_verifier(wire.provider(), Arc::new(UnavailableVerifier));
    let report = runner
        .run_turn(probe.request(), probe.control(CancelToken::new()))
        .await
        .expect("the turn ends");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    let provider_error = report
        .reason_codes
        .iter()
        .find(|code| code.code == "provider_error")
        .expect("provider_error stays on the failed terminal");
    let detail = provider_error.detail.clone().unwrap_or_default();
    assert!(
        detail.contains("header stage") && detail.contains("Transport"),
        "{detail:?}"
    );
    assert!(detail.contains("verification"), "{detail:?}");
    assert_eq!(
        wire.requests(),
        7,
        "one answered POST plus six attempts of the failing POST"
    );
    assert!(report.answer.is_empty());

    probe.cleanup();
}
