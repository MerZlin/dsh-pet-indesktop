//! **D-UP1**: the sentence "this is not a rate limit" is *in the turn's record*, not only
//! in the `ProviderErrorClass::remedy` docstring.
//!
//! `ProviderErrorClass` gained two variants (`QuotaExhausted`, `ContentFiltered`) whose
//! whole point is a condition the status line cannot express: an exhausted quota and a
//! content refusal both arrive on statuses that already mean something else (429 "come
//! back with less traffic", 400 "this request is malformed"). `remedy()` names what a
//! reader should do instead, and `pet-loop`'s `class_remedy` appends it to the
//! `reasonCodes[].detail` it assembles on the provider-failure paths.
//!
//! Unit tests can pin the class and the sentence; they cannot pin that the sentence
//! reaches the artifact a user reads. These four cases run a real turn (real store, real
//! tools, real policy) and read the terminal report back:
//!
//! * a spent quota ends `failed·provider_error` after **one** request, carrying both the
//!   class name and "not a rate limit" — the old reading of the same 429 was "come back
//!   later", which re-sent the request until the retry budget was gone;
//! * a content refusal says the policy is what to change, and is distinguishable from the
//!   bare `"{class:?}: {message}"` a `RequestRejected` produces;
//! * a plain rate limit is untouched: it is still repeated, and neither a turn that
//!   retried through it nor one that ran out of retries carries a remedy.
//!
//! The last two cases run against a real loopback endpoint rather than a scripted provider
//! on purpose. Retrying is not the loop's: `pet-loop` has no retry path for a provider
//! failure (`ProviderErrorClass::is_retryable` has exactly one consumer,
//! `RetryPolicy::decide` in `pet-providers`), so a scripted `Err` is observed **once** no
//! matter what class it carries. To see "a plain rate limit is still repeated" at all, the
//! request has to go through the transport that decides it — which is also the only way to
//! reach the real 429 → `RateLimited` classification.

use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

use pet_kernel::event::TerminalState;
use pet_kernel::ports::{
    BoxFut, ModelLimits, Provider, ProviderError, ProviderErrorClass, ProviderOutcome,
    ProviderRequest, ProviderSink,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity, IntentKind};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnReport, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::openai::{OpenAiCompatConfig, OpenAiCompatProvider};
use pet_store::{Store, StoreOptions};

const TEST_LIMITS: ModelLimits = ModelLimits {
    context_window: 131_072,
    max_output_tokens: 8_192,
};

/// One model request out of the script: an endpoint that answers with a failure, so no
/// tool is ever dispatched and no answer is ever settled.
struct ScriptedProvider {
    steps: Mutex<VecDeque<ProviderError>>,
    calls: AtomicU64,
}

impl ScriptedProvider {
    fn new(steps: Vec<ProviderError>) -> ScriptedProvider {
        ScriptedProvider {
            steps: Mutex::new(steps.into()),
            calls: AtomicU64::new(0),
        }
    }

    fn calls(&self) -> u64 {
        self.calls.load(Ordering::SeqCst)
    }
}

impl Provider for ScriptedProvider {
    fn provider_id(&self) -> &str {
        "test-up1-remedy"
    }

    fn default_model_id(&self) -> &str {
        "test-up1-remedy-model"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(TEST_LIMITS)
    }

    fn stream<'a>(
        &'a self,
        _request: ProviderRequest,
        _sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return Err(ProviderError::cancelled());
            }
            self.calls.fetch_add(1, Ordering::SeqCst);
            Err(self
                .steps
                .lock()
                .expect("steps")
                .pop_front()
                // Not a panic: a request this turn was not supposed to make has to show
                // up in the report and in the call count, not abort the test.
                .unwrap_or_else(|| {
                    ProviderError::new(
                        ProviderErrorClass::Internal,
                        "the script states every request this turn may make",
                    )
                }))
        })
    }
}

fn temp_root(label: &str) -> PathBuf {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-up1-remedy-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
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
    provider: Arc<ScriptedProvider>,
    identity: Identity,
    workspace: PathBuf,
}

impl Fixture {
    fn new(label: &str, steps: Vec<ProviderError>) -> Fixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:up1",
            1,
        ))
        .expect("store opens");
        Fixture {
            root,
            store,
            provider: Arc::new(ScriptedProvider::new(steps)),
            identity: Identity::new(
                "profile:test",
                "instance:up1",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
            workspace,
        }
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }

    fn request(&self, text: &str) -> TurnRequest {
        // No verification spec: this file is about the *provider failure* ledger, and a
        // declared criterion would add a second one to every detail under test.
        let payload = json!({"text": text, "verification": null});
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
            verification: None,
            attachments: Vec::new(),
        }
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(pet_loop::NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    /// A turn with no model script attached: the caller brings its own `Provider` (the
    /// loopback endpoint, in the rate-limit case).
    fn bare(label: &str) -> Fixture {
        Fixture::new(label, Vec::new())
    }

    fn scripted(&self) -> Arc<dyn Provider> {
        self.provider.clone()
    }

    async fn run(self: &Arc<Self>, provider: Arc<dyn Provider>, text: &str) -> TurnReport {
        let config = LoopConfig {
            provider_id: provider.provider_id().to_string(),
            model_id: provider.default_model_id().to_string(),
            // Nothing here writes a file, so the permission surface only has to be one
            // the loop will run under.
            interactive: true,
            ui_available: true,
            mode: pet_kernel::ports::PermissionMode::Interactive,
            ..LoopConfig::default()
        };
        let runner = TurnRunner::new(
            self.store.clone(),
            provider,
            pet_tools::registry(&self.workspace),
            PolicyConfig::for_workspace(&display(&self.workspace), 1)
                .journal_root(&display(&self.root.join("store"))),
            Arc::new(ProcessVerifier::new()),
            config,
        );
        runner
            .run_turn(self.request(text), self.control())
            .await
            .expect("the turn runs")
    }
}

fn details(report: &TurnReport) -> String {
    report
        .reason_codes
        .iter()
        .filter_map(|code| code.detail.clone())
        .collect::<Vec<_>>()
        .join(" | ")
}

// ---------------------------------------------------------------------------
// A real loopback endpoint, for the case whose fact lives in the transport: the retry
// policy. It answers from a script, one response per request.
// ---------------------------------------------------------------------------

/// The plain rate-limit body: `rate_limit_exceeded` is not one of the two condition
/// codes, so the status alone decides — `RateLimited`, which is retryable.
const RATE_LIMITED_BODY: &str =
    "{\"error\":{\"message\":\"rate limit reached for requests\",\"code\":\"rate_limit_exceeded\"}}";

#[derive(Clone)]
enum Reply {
    Status { code: u16, body: &'static str },
    Answer(String),
}

struct Wire {
    base_url: String,
    requests: Arc<AtomicUsize>,
}

impl Wire {
    async fn start(replies: Vec<Reply>) -> Wire {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("local address");
        let requests = Arc::new(AtomicUsize::new(0));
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
                        // The last entry repeats: a turn that asks more often than the
                        // script says still gets an answer, and the count says so.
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

    fn requests(&self) -> usize {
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
    // The request body is read to its end before answering, so closing the socket
    // cannot reset a response the client is still reading.
    let response = match reply {
        Reply::Answer(body) => format!(
            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        ),
        Reply::Status { code, body } => format!(
            "HTTP/1.1 {code} Scripted\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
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

fn final_text_body(text: &str) -> String {
    let chunk = json!({
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
    });
    let line: Value = chunk;
    format!("data: {line}\n\ndata: [DONE]\n\n")
}

/// The core case: an exhausted quota is not congestion.
///
/// The message is the shape a real 429 with `insufficient_quota` carries, and the
/// assertion is on the *record*: the class name and the "not a rate limit" sentence both
/// land in `reasonCodes[].detail`, and the turn spent exactly one request finding out.
#[tokio::test(flavor = "multi_thread")]
async fn a_quota_exhausted_turn_tells_the_user_it_is_not_a_rate_limit() {
    let message =
        "at the header stage, HTTP 429: {\"error\":{\"code\":\"insufficient_quota\"}}".to_string();
    let fixture = Arc::new(Fixture::new(
        "quota",
        vec![ProviderError::new(
            ProviderErrorClass::QuotaExhausted,
            message.clone(),
        )],
    ));
    let report = fixture
        .run(fixture.scripted(), "ask once against a spent account")
        .await;

    let detail = details(&report);
    println!(
        "D-UP1 quota observed: terminal={:?} codes={:?} modelCalls={} providerCalls={}",
        report.terminal_state,
        report
            .reason_codes
            .iter()
            .map(|code| code.code.as_str())
            .collect::<Vec<_>>(),
        report.model_calls,
        fixture.provider.calls()
    );
    println!("D-UP1 quota detail: {detail}");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "provider_error");
    // The class name is on the record: a reader can tell *which* failure this was.
    assert!(
        detail.contains("QuotaExhausted"),
        "the detail has to name the class, got {detail:?}"
    );
    // The remedy is on the record: the old reading of this same 429 was "come back
    // later", which is what burned the retry budget against an empty account.
    assert!(
        detail.contains("not a rate limit"),
        "the detail has to say this is not a rate limit, got {detail:?}"
    );
    assert!(
        detail.contains("What to do:"),
        "the remedy has to arrive as the turn's own sentence, got {detail:?}"
    );
    // One request, no retry: waiting does not refill an account.
    assert_eq!(
        fixture.provider.calls(),
        1,
        "a spent quota must not be retried, got {} request(s); detail={detail:?}",
        fixture.provider.calls()
    );

    fixture.cleanup();
}

/// The other class the status line cannot express: a well-formed request the endpoint
/// declined to run. Saying "malformed" here sends the reader to fix the wrong thing.
#[tokio::test(flavor = "multi_thread")]
async fn a_content_filtered_turn_says_content_policy_not_malformed_request() {
    let message = "at the header stage, HTTP 400: {\"error\":{\"message\":\"Your request was \
                   rejected as a result of our safety system.\",\"code\":\"content_policy_violation\"}}"
        .to_string();
    let fixture = Arc::new(Fixture::new(
        "content",
        vec![ProviderError::new(
            ProviderErrorClass::ContentFiltered,
            message.clone(),
        )],
    ));
    let report = fixture
        .run(fixture.scripted(), "ask for something the endpoint refuses")
        .await;

    let detail = details(&report);
    println!(
        "D-UP1 content observed: terminal={:?} codes={:?} modelCalls={} providerCalls={}",
        report.terminal_state,
        report
            .reason_codes
            .iter()
            .map(|code| code.code.as_str())
            .collect::<Vec<_>>(),
        report.model_calls,
        fixture.provider.calls()
    );
    println!("D-UP1 content detail: {detail}");

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "provider_error");
    assert!(
        detail.contains("content policy"),
        "the detail has to name the policy as the reason, got {detail:?}"
    );
    // The discriminator against `RequestRejected`, which produces exactly
    // `"{class:?}: {message}"` and nothing else: this detail is longer than that shape,
    // and by the sentence that says so.
    let bare = format!("{:?}: {message}", ProviderErrorClass::ContentFiltered);
    assert_ne!(
        detail, bare,
        "the detail must not be the bare class-plus-message shape, got {detail:?}"
    );
    assert!(
        detail.contains("What to do:"),
        "the remedy has to arrive as the turn's own sentence, got {detail:?}"
    );
    assert!(
        detail.contains("not because the request was malformed"),
        "the detail has to rule out the malformed-request reading, got {detail:?}"
    );

    fixture.cleanup();
}

/// The control: the two new classes must not have taken the retry away from a plain
/// rate limit, and must not have put words in its mouth.
///
/// The request goes over a real socket so the transport's own `RetryPolicy` decides: a
/// scripted `Provider` error is observed by the loop exactly once whatever its class,
/// because retrying is not the loop's. This is the same shape
/// `crates/pet-providers/tests/retry_over_http.rs` uses to count "a 429 costs two
/// requests", moved up one layer.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_plain_rate_limit_is_still_retried_and_carries_no_remedy() {
    let wire = Wire::start(vec![
        Reply::Status {
            code: 429,
            body: RATE_LIMITED_BODY,
        },
        Reply::Answer(final_text_body("the answer the turn came back with")),
    ])
    .await;
    let fixture = Arc::new(Fixture::bare("rate-limited"));
    let report = fixture.run(wire.provider(), "ask once too often").await;

    let detail = details(&report);
    println!(
        "D-UP1 rate-limit observed: terminal={:?} codes={:?} modelCalls={} httpRequests={}",
        report.terminal_state,
        report
            .reason_codes
            .iter()
            .map(|code| code.code.as_str())
            .collect::<Vec<_>>(),
        report.model_calls,
        wire.requests()
    );
    println!("D-UP1 rate-limit detail: {detail}");

    assert!(
        wire.requests() >= 2,
        "a plain rate limit is still worth asking again, got {} request(s)",
        wire.requests()
    );
    // The turn really did come back with an answer, so the retry succeeded rather than
    // the budget running out: the assertion below is about a *delivered* turn.
    assert_ne!(
        report.terminal_state,
        TerminalState::Failed,
        "the retried request was answered, so the turn must not settle failed: {detail:?}"
    );
    assert!(
        !detail.contains("What to do:"),
        "a rate limit has no remedy of its own, so nothing may be added to a turn that \
         retried and delivered; got {detail:?}"
    );

    fixture.cleanup();
}

/// The same rate limit, with the retry budget spent: what the *failure* detail says.
///
/// A delivered turn's detail says nothing about the failures it retried through, so the
/// assertion above cannot rule out a remedy on the rate-limit detail itself. Here every
/// response is the same 429, the transport spends its retries, and the turn settles on
/// the provider failure — whose detail has to be the old `"{class:?}: {message}"` shape,
/// one character longer than nothing.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn an_exhausted_rate_limit_still_reads_as_a_plain_rate_limit() {
    let wire = Wire::start(vec![Reply::Status {
        code: 429,
        body: RATE_LIMITED_BODY,
    }])
    .await;
    let fixture = Arc::new(Fixture::bare("rate-limited-out"));
    let report = fixture.run(wire.provider(), "keep asking").await;

    let detail = details(&report);
    println!(
        "D-UP1 rate-limit-exhausted observed: terminal={:?} codes={:?} modelCalls={} \
         httpRequests={}",
        report.terminal_state,
        report
            .reason_codes
            .iter()
            .map(|code| code.code.as_str())
            .collect::<Vec<_>>(),
        report.model_calls,
        wire.requests()
    );
    println!("D-UP1 rate-limit-exhausted detail: {detail}");

    assert!(
        wire.requests() >= 2,
        "the transport has to have retried before giving up, got {} request(s)",
        wire.requests()
    );
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "provider_error");
    assert!(
        detail.contains("RateLimited"),
        "the detail has to name the class, got {detail:?}"
    );
    assert!(
        !detail.contains("What to do:"),
        "a rate limit has no remedy of its own: its detail must stay the bare \
         class-plus-message shape, got {detail:?}"
    );
    // The endpoint's own words survive into the record: the base detail is untouched.
    assert!(
        detail.contains("rate limit reached for requests"),
        "the endpoint's message has to be on the record, got {detail:?}"
    );

    fixture.cleanup();
}
