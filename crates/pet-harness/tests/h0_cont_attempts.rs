//! H0-A10 and the wire half of H0-A13: what the adapter puts on the wire and what the
//! turn books for it. These are regression tests for the behaviour as it stands today.
//!
//! **A10.** The adapter retries inside one `Provider::stream` call (429/5xx/transport) and
//! reports how many HTTP attempts it spent; the loop books one usage row per attempt it
//! sent, with `attempt` the ordinal that attempt reached. `model_calls` counts those wire
//! attempts, so `maxModelRequests` and the endpoint's log agree — a ceiling of one really
//! is one request.
//!
//! **A13.** A downgrade (`reasoning_enabled = false`) is written in the endpoint's own
//! dialect: `reasoning_effort: "none"` for OpenAI-compatible endpoints, `thinking:
//! {"type": "disabled"}` for DeepSeek-style ones, and no field at all where the dialect
//! has none. A downgrade the far side ignores is not a downgrade, so an unsupported
//! dialect is recorded as a `continuation` instead of being claimed.
//!
//! Every test here runs by default: none carries `#[ignore]`.
//!
//! Run them with:
//! `cargo test -p pet-harness --test h0_cont_attempts -- --nocapture`

use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

use serde_json::json;

use pet_kernel::ports::{ModelLimits, PermissionMode};
use pet_kernel::{
    AcceptOutcome, CancelToken, DedupKey, Identity, IntentKind, VerifyMode, VerifySpec,
};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnReport, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::openai::{OpenAiCompatConfig, OpenAiCompatProvider, ReasoningDialect};
use pet_store::{Store, StoreOptions};

/// One usable SSE answer.
const OK_STREAM: &str = "data: {\"choices\":[{\"delta\":{\"content\":\"ok\"}}]}\n\n\
data: {\"choices\":[{\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n\
data: [DONE]\n\n";

/// A response that produced reasoning and then hit the output limit: the one shape that
/// triggers the downgrade path (`finalize_length` with `reasoning_only_length`).
const REASONING_ONLY_LENGTH: &str = "data: {\"choices\":[{\"delta\":{\"reasoning\":\"thinking \
about it\"}}]}\n\ndata: {\"choices\":[{\"delta\":{},\"finish_reason\":\"length\"}]}\n\n\
data: [DONE]\n\n";

/// A stream that reported its usage and then ended without its terminator: a `200` whose
/// body broke after a usage object arrived, so the ledger keeps the measurement and the
/// failure names the stream stage (H0-A20).
const USAGE_THEN_DROP: &str = "data: {\"choices\":[{\"delta\":{\"content\":\"half an answer\"}}]}\
\n\ndata: {\"usage\":{\"prompt_tokens\":11,\"completion_tokens\":3,\"total_tokens\":14}}\n\n";

#[derive(Clone, Copy)]
enum Reply {
    /// `503` with nothing else: the retryable class.
    Unavailable,
    /// `200` with this stream.
    Sse(&'static str),
}

struct Endpoint {
    base_url: String,
    seen: Arc<AtomicUsize>,
    bodies: Arc<Mutex<Vec<String>>>,
}

impl Endpoint {
    async fn start(replies: Vec<Reply>) -> Endpoint {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("local address");
        let seen = Arc::new(AtomicUsize::new(0));
        let counter = Arc::clone(&seen);
        let bodies = Arc::new(Mutex::new(Vec::new()));
        let recorded = Arc::clone(&bodies);
        let queue = Arc::new(replies);
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                let index = counter.fetch_add(1, Ordering::SeqCst);
                let reply = queue[index.min(queue.len().saturating_sub(1))];
                let recorded = Arc::clone(&recorded);
                tokio::spawn(async move {
                    let Some((stream, request)) = read_request(stream).await else {
                        return;
                    };
                    recorded.lock().expect("bodies").push(request);
                    let (status, body) = match reply {
                        Reply::Unavailable => ("503 Service Unavailable", ""),
                        Reply::Sse(body) => ("200 OK", body),
                    };
                    respond(stream, body, status).await;
                });
            }
        });
        Endpoint {
            base_url: format!("http://{address}"),
            seen,
            bodies,
        }
    }

    fn requests(&self) -> usize {
        self.seen.load(Ordering::SeqCst)
    }

    fn bodies(&self) -> Vec<String> {
        self.bodies.lock().expect("bodies").clone()
    }

    /// The JSON body of the given request, or a panic naming what was captured.
    fn body_json(&self, index: usize) -> serde_json::Value {
        let bodies = self.bodies();
        let body = bodies
            .get(index)
            .unwrap_or_else(|| panic!("only {} request(s) reached the endpoint", bodies.len()));
        let start = body.find('{').unwrap_or(0);
        serde_json::from_str(&body[start..]).expect("the request body is JSON")
    }

    fn provider(&self) -> Arc<OpenAiCompatProvider> {
        self.provider_with(ReasoningDialect::default())
    }

    fn provider_with(&self, dialect: ReasoningDialect) -> Arc<OpenAiCompatProvider> {
        let limits = ModelLimits {
            context_window: 131_072,
            max_output_tokens: 8_192,
        };
        let mut config = OpenAiCompatConfig::new(&self.base_url, "loopback-model", limits);
        config.reasoning_dialect = dialect;
        Arc::new(
            OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider"),
        )
    }
}

async fn read_request(mut stream: TcpStream) -> Option<(TcpStream, String)> {
    let mut buffer = Vec::new();
    let mut chunk = [0u8; 4_096];
    let head_end = loop {
        match stream.read(&mut chunk).await {
            Ok(0) | Err(_) => return None,
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
        if let Some(at) = buffer.windows(4).position(|window| window == b"\r\n\r\n") {
            break at + 4;
        }
        if buffer.len() > 1024 * 1024 {
            return None;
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
    Some((stream, String::from_utf8_lossy(&buffer).to_string()))
}

async fn respond(mut stream: TcpStream, body: &str, status: &str) {
    let response = format!(
        "HTTP/1.1 {status}\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\n\
         Connection: close\r\n\r\n{body}",
        body.len()
    );
    let _ = stream.write_all(response.as_bytes()).await;
    let _ = stream.flush().await;
    let _ = stream.shutdown().await;
}

fn display(path: &std::path::Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-h0-a10-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("root");
    root
}

/// Runs one turn against `endpoint`. `max_requests` is the caller's own ceiling.
async fn run_turn(
    endpoint: &Endpoint,
    root: &std::path::Path,
    max_requests: u64,
) -> (TurnReport, usize) {
    run_turn_with(endpoint, root, max_requests, endpoint.provider()).await
}

/// The same turn against a provider built with a particular dialect.
async fn run_turn_with(
    endpoint: &Endpoint,
    root: &std::path::Path,
    max_requests: u64,
    provider: Arc<OpenAiCompatProvider>,
) -> (TurnReport, usize) {
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:a10",
        "instance:a10",
        1,
    ))
    .expect("store");
    let policy = PolicyConfig::for_workspace(&display(&workspace), 1)
        .journal_root(&display(&root.join("store")));
    let mut config = LoopConfig {
        provider_id: "openai".to_string(),
        model_id: "loopback-model".to_string(),
        mode: PermissionMode::Interactive,
        interactive: true,
        ui_available: true,
        ..LoopConfig::default()
    };
    config.budget.max_model_requests = Some(max_requests);
    config.budget.max_wall_clock_ms = 60_000;
    config.wall_clock_explicit = true;
    let runner = TurnRunner::new(
        store.clone(),
        provider,
        pet_tools::registry(&workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        config,
    );
    let identity = Identity::new(
        "profile:a10",
        "instance:a10",
        1,
        "backend:local",
        "session:a10",
        "branch:a10",
    )
    .with_turn("turn:a10");
    let payload = json!({"text": "answer"});
    let dedup = DedupKey::from_identity(&identity, "submission:a10");
    let receipt = match store
        .accept_submission(&dedup, &payload, "receipt:a10", None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("the submission id is already used"),
    };
    let request = TurnRequest {
        identity: identity.clone(),
        submission_id: "submission:a10".to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: "answer".to_string(),
        verification: Some(VerifySpec {
            mode: VerifyMode::Command,
            command: Vec::new(),
            cwd: workspace.clone(),
            expect_exit_code: 0,
            expect_file: None,
            expect_digest: None,
            artifacts: Vec::new(),
        }),
        attachments: Vec::new(),
    };
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    let report = runner
        .run_turn(request, control)
        .await
        .expect("the turn runs");
    let seen = endpoint.requests();
    (report, seen)
}

/// **A10.** `maxModelRequests: 1` must mean one HTTP request on the wire, and the usage
/// ledger's `attempt` must be the ordinal the request actually reached.
#[tokio::test(flavor = "multi_thread")]
async fn one_request_budget_means_one_http_request() {
    let endpoint = Endpoint::start(vec![
        Reply::Unavailable,
        Reply::Unavailable,
        Reply::Sse(OK_STREAM),
    ])
    .await;
    let root = temp_root("budget");
    let (report, seen) = run_turn(&endpoint, &root, 1).await;

    assert_eq!(
        seen, 1,
        "the caller set a one-request ceiling and the endpoint saw {seen} request(s); the \
         adapter retried inside a single `stream` call"
    );
    let attempts: Vec<u32> = report.request_usage.iter().map(|row| row.attempt).collect();
    assert_eq!(
        attempts.len(),
        seen,
        "the usage ledger books {} row(s) for {seen} real HTTP request(s): every attempt that \
         reached the endpoint must have its own row",
        attempts.len()
    );
    assert_eq!(
        attempts,
        (1..=seen as u32).collect::<Vec<_>>(),
        "`attempt` is the ordinal a request reached, not a count to be summed: the ledger \
         says {attempts:?} for {seen} request(s)"
    );
    assert_eq!(
        report.model_calls as usize, seen,
        "model_calls says {} request(s) for {seen} that reached the endpoint",
        report.model_calls
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// **A10, the general case.** A ceiling of three is three attempts on the wire, and the
/// turn's own count of what it spent says three.
#[tokio::test(flavor = "multi_thread")]
async fn the_request_ceiling_counts_http_attempts_not_logical_calls() {
    let endpoint = Endpoint::start(vec![Reply::Unavailable]).await;
    let root = temp_root("ceiling");
    let (report, seen) = run_turn(&endpoint, &root, 3).await;

    let attempts: Vec<u32> = report.request_usage.iter().map(|row| row.attempt).collect();
    println!(
        "H0-A10 observed: endpoint saw {seen} HTTP request(s); ledger attempt ordinals \
         {attempts:?}; model_calls={}",
        report.model_calls
    );
    assert_eq!(
        seen, 3,
        "a three-request ceiling put {seen} request(s) on the wire"
    );
    assert_eq!(
        report.model_calls, 3,
        "the turn has to count the requests it actually spent"
    );
    assert_eq!(
        attempts.len(),
        seen,
        "the ledger books {} row(s) for {seen} request(s)",
        attempts.len()
    );
    assert_eq!(
        attempts,
        (1..=seen as u32).collect::<Vec<_>>(),
        "`attempt` is the ordinal a request reached, so the rows must read 1..={seen}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// **A20.** A stream that reported usage and then broke is not a request of unknown cost:
/// the ledger books the usage that arrived before the break, and the failure names the
/// stage that broke (H0-A20).
#[tokio::test(flavor = "multi_thread")]
async fn usage_reported_before_a_broken_stream_is_what_the_ledger_books() {
    let endpoint = Endpoint::start(vec![Reply::Sse(USAGE_THEN_DROP)]).await;
    let root = temp_root("observed-usage");
    let (report, seen) = run_turn(&endpoint, &root, 8).await;
    assert_eq!(seen, 1, "the broken stream is not retried: it was a 200");

    let row = report
        .request_usage
        .first()
        .expect("a failed request is still booked");
    println!(
        "H0-A20 observed: usageSource={:?}; input={}; output={}; missing={:?}",
        row.usage.source, row.usage.input_tokens, row.usage.output_tokens, row.usage.missing
    );
    assert_eq!(
        row.usage.input_tokens, 11,
        "the stream reported 11 input tokens before it broke; the ledger says {}",
        row.usage.input_tokens
    );
    assert_eq!(row.usage.output_tokens, 3);
    assert!(
        row.usage.is_measured(),
        "a usage object arrived on this request, so the row is a measurement"
    );
    assert!(
        row.usage.missing.is_none(),
        "a measured request must not also claim an absence: {:?}",
        row.usage.missing
    );
    assert!(
        !report.usage_missing_requests.contains(&row.request_id),
        "this request measured itself, so it is not one of the missing ones"
    );
    // The stage is a fact about the failure, not only about the accounting: a request that
    // answered and then broke says so, and one that never reached the endpoint says that
    // instead. The reason code carries it (H0-A20).
    let detail = report
        .reason_codes
        .iter()
        .filter_map(|code| code.detail.clone())
        .collect::<Vec<_>>()
        .join(" | ");
    println!("H0-A20 failure detail: {detail}");
    assert!(
        detail.contains("at the stream stage"),
        "the failure has to say which stage broke: {detail}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// **A20, the other half.** A request that never got a body is still an absence, and it
/// says which absence it is. This is the control for the test above: naming an absence
/// must not turn every failure into a measurement.
#[tokio::test(flavor = "multi_thread")]
async fn a_request_that_never_got_a_body_still_says_so() {
    let endpoint = Endpoint::start(vec![Reply::Unavailable]).await;
    let root = temp_root("no-body");
    let (report, seen) = run_turn(&endpoint, &root, 1).await;
    assert_eq!(seen, 1);

    let row = report
        .request_usage
        .first()
        .expect("a failed request is booked");
    println!(
        "H0-A20 control: usageSource={:?}; missing={:?}",
        row.usage.source, row.usage.missing
    );
    assert!(
        !row.usage.is_measured(),
        "a 503 carried no usage object, so this row is not a measurement"
    );
    let reason = row
        .usage
        .missing
        .as_ref()
        .map(|missing| missing.reason.as_str())
        .unwrap_or_default();
    assert_eq!(
        reason, "http_error_no_body",
        "a request that never received a body says exactly that"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// **A13, the wire half.** The downgraded request must carry the dialect's own "do not
/// think" field. An empty `reasoning` object is not a downgrade: it is a field the
/// endpoint is free to ignore.
#[tokio::test(flavor = "multi_thread")]
async fn the_downgrade_request_carries_the_dialects_own_close_field() {
    let endpoint = Endpoint::start(vec![
        Reply::Sse(REASONING_ONLY_LENGTH),
        Reply::Sse(OK_STREAM),
    ])
    .await;
    let root = temp_root("downgrade");
    let (report, seen) = run_turn(&endpoint, &root, 8).await;
    assert!(
        seen >= 2,
        "the length downgrade has to have produced a second request (saw {seen}); report: {:?}",
        report.reason_codes
    );
    let downgraded = endpoint.body_json(1);
    println!(
        "H0-A13 observed: downgraded request keys: {:?}; reasoning_effort: {}; thinking: {}",
        downgraded
            .as_object()
            .map(|object| object.keys().cloned().collect::<Vec<_>>())
            .unwrap_or_default(),
        downgraded
            .get("reasoning_effort")
            .cloned()
            .unwrap_or(json!(null)),
        downgraded.get("thinking").cloned().unwrap_or(json!(null))
    );
    assert_eq!(
        downgraded.get("reasoning_effort"),
        Some(&json!("none")),
        "the OpenAI-compatible dialect spells \"do not think\" as `reasoning_effort: none`"
    );
    assert!(
        downgraded.get("reasoning").is_none(),
        "an empty `reasoning` object was never a downgrade: {:?}",
        downgraded.get("reasoning")
    );
    // The history half of A13 ("reasoning already produced still travels") is asserted
    // where a history with reasoning exists: `pet-providers`
    // `openai::tests::a_downgraded_request_still_replays_the_reasoning_it_was_given`.
    // This turn never records the truncated attempt as an assistant message, so there is
    // no such history to check here — asserting it would be asserting a different turn.
    let second = endpoint.body_json(1);
    assert!(
        second["messages"]
            .as_array()
            .is_some_and(|messages| messages.iter().all(|message| {
                message.get("reasoning_content").is_none() || message["reasoning_content"] != ""
            })),
        "a downgraded request must not invent empty reasoning for a turn that never reasoned"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// **A13, the honest half.** A dialect with no "do not think" field cannot be downgraded,
/// and the record says exactly that: the finalization's downgrade kind is a
/// `continuation`, not `disable_reasoning`, and the request carries no placeholder object.
///
/// The contrast case is the same turn against a dialect that *can* spell it, whose record
/// says `disable_reasoning`. Two dialects, one turn each, so "the record follows the wire"
/// is machine-checked rather than asserted in prose.
#[tokio::test(flavor = "multi_thread")]
async fn a_dialect_with_no_close_field_is_recorded_as_a_continuation() {
    for (dialect, expected_kind) in [
        (ReasoningDialect::OpenAiEffort, "disable_reasoning"),
        (ReasoningDialect::Unsupported, "continuation"),
    ] {
        let endpoint = Endpoint::start(vec![
            Reply::Sse(REASONING_ONLY_LENGTH),
            Reply::Sse(OK_STREAM),
        ])
        .await;
        let root = temp_root(&format!("dialect-{expected_kind}"));
        let (report, seen) =
            run_turn_with(&endpoint, &root, 8, endpoint.provider_with(dialect)).await;
        assert!(
            seen >= 2,
            "the downgrade has to have been attempted: {seen}"
        );

        let record = read_finalization_record(&root, &report);
        assert_eq!(
            record["finalization"]["downgrade"]["kind"],
            json!(expected_kind),
            "{dialect:?} produced this downgrade record: {record}"
        );
        let second = endpoint.body_json(1);
        if dialect == ReasoningDialect::Unsupported {
            for field in [
                "reasoning",
                "reasoning_effort",
                "thinking",
                "enable_thinking",
            ] {
                assert!(
                    second.get(field).is_none(),
                    "an unsupported dialect writes no reasoning control, {field:?} is present: \
                     {second}"
                );
            }
        } else {
            assert_eq!(second["reasoning_effort"], json!("none"));
        }
        let _ = std::fs::remove_dir_all(&root);
    }
}

/// The one finalization record this turn wrote, read back from the store it landed in.
fn read_finalization_record(root: &std::path::Path, report: &TurnReport) -> serde_json::Value {
    let reference = report
        .finalization_records
        .first()
        .expect("the length recovery writes one finalization record");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:a10",
        "instance:a10",
        1,
    ))
    .expect("store");
    let bytes = store.get_blob(&reference.digest).expect("the record blob");
    serde_json::from_slice(&bytes).expect("the record is JSON")
}
