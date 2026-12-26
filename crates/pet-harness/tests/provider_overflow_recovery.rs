//! A real context-length rejection is recovered by a **bounded** shrink, and nothing
//! else about a 400 changes.
//!
//! Upstream reference (semantics, ported; no code copied):
//!
//! * `zcode` `apps/zcode-cli/packages/core/src/runtime/helpers/model-errors.ts:252-260`
//!   — the marker set (`context_length_exceeded`, `context_window_exceeded`,
//!   `prompt_too_long`, …) plus the message predicates at `:354-364`: "the endpoint said
//!   the prompt does not fit", never "any 400 is worth repeating";
//! * `zcode` `apps/zcode-cli/packages/core/src/runtime/methods/compact-active.ts:288-325`
//!   — `reselectEntriesAfterPromptTooLong` → `truncateEntriesAfterPromptTooLong` → a
//!   bounded error. Two bounded steps, then stop. Never a while-true.
//!
//! What this file pins, against a **real socket** producing the real HTTP shape:
//!
//! 1. an overflow is recognised by its own shape and recovered by one bounded shrink,
//!    and the second request is measurably smaller than the one that was rejected;
//! 2. the shrink is a compaction with a durable record, and it never splits a tool call
//!    from its result;
//! 3. the recovery is bounded: when the window the last bounded step narrowed to cannot
//!    hold the prompt, the turn stops asking — the refusal comes back as an error **and**
//!    is settled as `failed` / `context_overflow_unrecoverable`, with no further request
//!    dialled and the work already committed still durable in the log;
//! 4. a 400 that is *not* an overflow is still not retried — one request, one verdict;
//! 5. a shrink that cannot make the prompt smaller is not re-sent at all;
//! 6. the pre-send refusal delivers what the turn already committed (R3-5): `Err` and the
//!    settled terminal are not alternatives, and the terminal carries this turn's own
//!    operations in `partialResultsRef` and the open item in `pendingItems` — the same two
//!    fields the endpoint-rejection path already handed over
//!    (`H0-W44-PROVIDER-OVERFLOW-RED-2026-11-17.md` §7.1, closed by
//!    `H0-W51-OVERFLOW-DELIVERY-2026-11-17.md`);
//! 7. a **stop checkpoint** whose own prompt does not fit is the gate's fact, not the
//!    turn's: the answer stands, a declared criterion is still judged by its verifier, and
//!    the same refusal on a *work* request keeps `failed · context_overflow_unrecoverable`.
//!    The two are told apart by which request the endpoint refused.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

use pet_kernel::canonical::payload_digest;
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
use pet_providers::openai::{OpenAiCompatConfig, OpenAiCompatProvider};
use pet_store::{NewEvent, Store, StoreOptions};

// ---------------------------------------------------------------------------
// The real shapes. These are the bodies OpenAI-compatible endpoints answer with,
// captured verbatim from the ecosystem's own error vocabulary.
// ---------------------------------------------------------------------------

/// `400` with the context-length code and the "reduce the length of the messages"
/// sentence — the shape a real endpoint sends when the prompt does not fit.
const CONTEXT_LENGTH_BODY: &str = concat!(
    r#"{"error":{"message":"This model's maximum context length is 12000 tokens. "#,
    r#"However, your messages resulted in 18421 tokens. Please reduce the length of the messages.","#,
    r#""type":"invalid_request_error","param":null,"code":"context_length_exceeded"}}"#
);

/// `400` for a bad parameter: a verdict on this request, with nothing to shrink.
const PLAIN_REJECTION_BODY: &str = concat!(
    r#"{"error":{"message":"Unsupported parameter: 'logprobs' is not supported with this model.","#,
    r#""type":"invalid_request_error","param":"logprobs","code":"unsupported_parameter"}}"#
);

// ---------------------------------------------------------------------------
// A loopback endpoint serving one reply per request, and recording every body.
// ---------------------------------------------------------------------------

/// The sentence every compaction summary request opens with (W9-SUMKEY/F4).
///
/// A copy of `pet_context::SUMMARY_REQUEST_RULE`'s first clause rather than an import:
/// this file talks to the harness over a socket and does not link the context assembler.
/// If that opening ever changes, a summary request stops being recognised here, it
/// consumes a queued `Reply`, and the request-count assertions below fail — so the copy
/// is guarded by the very tests that read the count.
const SUMMARY_REQUEST_MARKER: &str = "You are compacting earlier turns of the same task";

/// A summary the model could really have written: `unfinished` is the only required key.
const SUMMARY_ANSWER: &str = r#"{"unfinished":[],"facts":[],"decisions":[]}"#;

/// Whether this request body is the harness asking for a compaction summary.
fn is_summary_request(body: &str) -> bool {
    body.contains(SUMMARY_REQUEST_MARKER)
}

#[derive(Clone)]
enum Reply {
    /// HTTP 400 with this body.
    Rejected(String),
    /// HTTP 200 SSE with this body.
    Streamed(String),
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
        // Which queued `Reply` the next scripted request gets. Deliberately **not** the
        // request counter: a compaction summary request is a request the endpoint served
        // (it is counted and recorded), but it is not one of the scripted turns, so it must
        // not advance this index — sharing one atomic for both is what answered the first
        // scripted request with the reply meant for the second.
        let scripted = Arc::new(AtomicUsize::new(0));
        let script = Arc::clone(&scripted);
        let bodies = Arc::new(Mutex::new(Vec::new()));
        let recorded = Arc::clone(&bodies);
        let queue = Arc::new(replies);
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                let recorded = Arc::clone(&recorded);
                let counter = Arc::clone(&counter);
                let script = Arc::clone(&script);
                let queue = Arc::clone(&queue);
                tokio::spawn(async move {
                    let Some((stream, body)) = read_request(stream).await else {
                        return;
                    };
                    // A compaction summary request is a real request and a real ledger row,
                    // so it is counted and recorded like any other — but it is not one of the
                    // scripted turns this file queues, and letting it consume a `Reply` made
                    // the endpoint answer the *resend* with the rejection meant for the first
                    // request (W9-SUMKEY §5-B, W11-RED). It is answered with a usable summary
                    // so the fold proceeds deterministically.
                    let summary = is_summary_request(&body);
                    recorded.lock().expect("bodies").push(body);
                    if summary {
                        counter.fetch_add(1, Ordering::SeqCst);
                        serve(stream, Reply::Streamed(text_body(SUMMARY_ANSWER))).await;
                        return;
                    }
                    let index = {
                        counter.fetch_add(1, Ordering::SeqCst);
                        script.fetch_add(1, Ordering::SeqCst)
                    };
                    let at = index.min(queue.len().saturating_sub(1));
                    let reply = queue[at].clone();
                    serve(stream, reply).await;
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

    /// The requests that are part of this file's scripted conversation: everything the
    /// endpoint served except the compaction summary requests it answered itself.
    fn conversation_requests(&self) -> usize {
        self.bodies()
            .iter()
            .filter(|body| !is_summary_request(body))
            .count()
    }

    /// The recorded bodies of those requests, in order.
    fn conversation_bodies(&self) -> Vec<String> {
        self.bodies()
            .into_iter()
            .filter(|body| !is_summary_request(body))
            .collect()
    }

    fn bodies(&self) -> Vec<String> {
        self.bodies.lock().expect("bodies").clone()
    }

    fn provider(&self, limits: ModelLimits) -> Arc<OpenAiCompatProvider> {
        let config = OpenAiCompatConfig::new(&self.base_url, "loopback-model", limits);
        Arc::new(
            OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider"),
        )
    }
}

/// Reads one request off the socket and returns the stream plus the body bytes.
async fn read_request(mut stream: TcpStream) -> Option<(TcpStream, String)> {
    let mut buffer = Vec::new();
    let mut chunk = [0u8; 4_096];
    let head_end = loop {
        match stream.read(&mut chunk).await {
            Ok(0) | Err(_) => return None,
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
        if let Some(at) = find(&buffer, b"\r\n\r\n") {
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
    let body = String::from_utf8_lossy(&buffer[head_end..]).to_string();
    Some((stream, body))
}

async fn serve(mut stream: TcpStream, reply: Reply) {
    let response = match reply {
        Reply::Rejected(body) => format!(
            "HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        ),
        Reply::Streamed(body) => format!(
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

fn text_body(text: &str) -> String {
    let chunk = json!({
        "id": "chatcmpl-a9",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": text},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
    });
    let mut body = sse(&chunk);
    body.push_str("data: [DONE]\n\n");
    body
}

/// One read-only tool call, so the turn commits a fact before the window closes.
fn tool_call_body() -> String {
    let call = json!({
        "id": "chatcmpl-a9",
        "object": "chat.completion.chunk",
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "tool_calls": [{
                "index": 0,
                "id": "call_1",
                "type": "function",
                "function": {"name": "fs_list", "arguments": json!({"path": "."}).to_string()},
            }]},
        }],
    });
    let finish = json!({
        "id": "chatcmpl-a9",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    });
    let mut body = sse(&call);
    body.push_str(&sse(&finish));
    body.push_str("data: [DONE]\n\n");
    body
}

/// One **write** tool call: the turn commits a change a partial delivery can name.
fn write_call_body(path: &str, content: &str) -> String {
    let call = json!({
        "id": "chatcmpl-a9",
        "object": "chat.completion.chunk",
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "tool_calls": [{
                "index": 0,
                "id": "call_1",
                "type": "function",
                "function": {
                    "name": "fs_write",
                    "arguments": json!({"path": path, "content": content}).to_string(),
                },
            }]},
        }],
    });
    let finish = json!({
        "id": "chatcmpl-a9",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    });
    let mut body = sse(&call);
    body.push_str(&sse(&finish));
    body.push_str("data: [DONE]\n\n");
    body
}

// ---------------------------------------------------------------------------
// Fixture: a real store, a real workspace, seeded history, and the loopback model.
// ---------------------------------------------------------------------------

/// A window a small model would declare: 14 336 tokens, a number **this fixture picks**.
///
/// N04 removed `MIN_SUPPORTED_CONTEXT_WINDOW` — a build-wide floor printed inside a refusal
/// reads as an admission rule ("this build needs at least N"), when the actionable fact is
/// the window the caller declared. So this is the fixture's own choice, not a claim about the
/// build. It still has to be large enough that the baseline prompt — base prompt, capability
/// snapshot and tool declarations — fits with room for a default answer: a smaller fixture
/// would measure the local refusal that happens *before* an endpoint is dialled instead of
/// the provider's rejection this file is about. It also has to be small enough that the
/// second step of `NEXT_SHRINK_PERCENTS` (50%, i.e. 7 168 tokens) leaves no room for the
/// baseline prompt, so the unrecoverable-overflow tests reach their local refusal and never
/// get a third conversation request served. At 75% (10 752) the folded prompt still fits and
/// really produces the one bounded resend.
const SMALL_WINDOW: ModelLimits = ModelLimits {
    context_window: 14_336,
    max_output_tokens: 500,
};

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    endpoint: Endpoint,
    identity: Identity,
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn seed_digest(seed: char) -> String {
    format!("sha256:{}", seed.to_string().repeat(64))
}

fn seed_reference(seed: char, preview: &str) -> Value {
    let digest = seed_digest(seed);
    json!({
        "blobId": format!("blob:{digest}"),
        "digest": digest,
        "totalBytes": preview.len(),
        "preview": preview,
        "durability": "fsynced",
        "reachable": true,
    })
}

/// Prior history, the way earlier turns left it: a task and an answer per turn, one
/// of them with a tool call and the result that answers it.
fn seed_history(store: &Store, turns: u64) {
    let mut events = Vec::new();
    for turn in 0..turns {
        let turn_id = format!("turn:seed{}", turn + 1);
        let identity = Identity::new(
            "profile:test",
            "instance:overflow",
            1,
            "backend:local-harness",
            "session:s1",
            "branch:b1",
        )
        .with_turn(&turn_id);
        let task = format!("seeded task {} {}", turn + 1, "x".repeat(1_400));
        events.push(NewEvent::new(
            format!("event:seed{}-user", turn + 1),
            Category::UserIntent,
            &identity,
            json!({
                "submissionId": format!("submission:seed{}", turn + 1),
                "acceptanceReceiptRef": format!("receipt:seed{}", turn + 1),
                "intentKind": "user_message",
                "sourceKind": "cli",
                "payloadDigest": seed_digest('a'),
                "canonicalizationVersion": "g1-cjson-v1",
                "contentRef": seed_reference('b', &task),
            }),
        ));
        events.push(NewEvent::new(
            format!("event:seed{}-answer", turn + 1),
            Category::ModelMessage,
            &identity,
            json!({
                "requestId": format!("request:seed{}", turn + 1),
                "providerId": "loopback-model",
                "modelId": "loopback-model",
                "finishReason": "stop",
                "blocks": [{"kind": "text",
                            "text": format!("seeded answer {} {}", turn + 1, "y".repeat(1_400))}],
            }),
        ));
    }
    // One call/result pair, oldest first, so a fold has to keep them together.
    let identity = Identity::new(
        "profile:test",
        "instance:overflow",
        1,
        "backend:local-harness",
        "session:s1",
        "branch:b1",
    )
    .with_turn("turn:seed1");
    events.push(NewEvent::new(
        "event:seed1-call".to_string(),
        Category::ToolCall,
        &identity,
        json!({
            "operationId": "operation:seed-1",
            "toolName": "fs.list",
            "toolImplementationVersion": "1",
            "argumentsDigest": seed_digest('c'),
            "effectClass": "read",
            "declaredReadOnly": true,
            "target": {"targetKind": "directory", "normalizedTarget": "."},
        }),
    ));
    events.push(NewEvent::new(
        "event:seed1-result".to_string(),
        Category::ToolResult,
        &identity,
        json!({
            "operationId": "operation:seed-1",
            "outcome": "succeeded",
            "pairState": "paired",
            "summary": "seeded listing",
            "outputRef": seed_reference('d', "seeded listing"),
            "outputDigest": seed_digest('d'),
        }),
    ));
    let written = store.append_events(events).expect("seed events");
    let last = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    store
        .publish_through("session:s1", "branch:b1", last)
        .expect("publish the seed");
}

impl Fixture {
    async fn new(label: &str, replies: Vec<Reply>, turns: u64) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-overflow-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:overflow",
            1,
        ))
        .expect("store opens");
        seed_history(&store, turns);
        Fixture {
            root,
            workspace,
            store,
            endpoint: Endpoint::start(replies).await,
            identity: Identity::new(
                "profile:test",
                "instance:overflow",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
        }
    }

    async fn run_result(&self) -> Result<TurnReport, pet_loop::LoopError> {
        self.run_result_with(false, true).await
    }

    /// The same turn with the two switches these tests need: whether the product's stop
    /// checkpoint runs, and whether the submission declares a criterion. Everything else is
    /// one fixture, so a difference between two runs is a difference these flags made.
    async fn run_result_with(
        &self,
        checkpoints: bool,
        verification: bool,
    ) -> Result<TurnReport, pet_loop::LoopError> {
        let argv: Vec<String> = if cfg!(windows) {
            ["cmd", "/c", "exit 0"]
        } else {
            ["sh", "-c", "exit 0"]
        }
        .iter()
        .map(|part| part.to_string())
        .collect();
        let mut payload = json!({"text": "finish the task"});
        let mut declared = None;
        if verification {
            payload["verification"] = json!({
                "command": argv,
                "cwd": display(&self.workspace),
                "expectExitCode": 0,
            });
            declared = Some(VerifySpec {
                mode: VerifyMode::Command,
                command: argv,
                cwd: self.workspace.clone(),
                expect_exit_code: 0,
                expect_file: None,
                expect_digest: None,
                artifacts: Vec::new(),
            });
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
        let request = TurnRequest {
            identity: self.identity.clone(),
            submission_id: "submission:sub1".to_string(),
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: "finish the task".to_string(),
            verification: declared,
            attachments: Vec::new(),
        };
        let config = LoopConfig {
            provider_id: "loopback-model".to_string(),
            model_id: "loopback-model".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            turn_checkpoints: checkpoints,
            ..LoopConfig::default()
        };
        let runner = TurnRunner::new(
            self.store.clone(),
            self.endpoint.provider(SMALL_WINDOW),
            pet_tools::registry(&self.workspace),
            PolicyConfig::for_workspace(&display(&self.workspace), 1)
                .journal_root(&display(&self.root.join("store"))),
            Arc::new(ProcessVerifier::new()),
            config,
        );
        runner
            .run_turn(
                request,
                TurnControl {
                    cancel: CancelToken::new(),
                    display: Arc::new(NullDisplay),
                    approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                    steering: Arc::new(SharedSteering::new()),
                },
            )
            .await
    }

    async fn run(&self) -> TurnReport {
        self.run_result().await.expect("the turn runs")
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
    }

    fn cleanup(self) {
        drop(self.store);
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

fn reason_codes(report: &TurnReport) -> String {
    report
        .reason_codes
        .iter()
        .map(|code| format!("{}: {}", code.code, code.detail.clone().unwrap_or_default()))
        .collect::<Vec<_>>()
        .join(" | ")
}

fn body_json(body: &str) -> Value {
    serde_json::from_str(body).unwrap_or(Value::Null)
}

/// Every `tool` message in the request answers an assistant `tool_calls` entry.
fn tool_pairs_are_intact(body: &Value) -> bool {
    let messages = body["messages"].as_array().cloned().unwrap_or_default();
    let mut open: Vec<String> = Vec::new();
    for message in &messages {
        match message["role"].as_str().unwrap_or_default() {
            "assistant" => {
                for call in message["tool_calls"]
                    .as_array()
                    .cloned()
                    .unwrap_or_default()
                {
                    open.push(call["id"].as_str().unwrap_or_default().to_string());
                }
            }
            "tool" => {
                let id = message["tool_call_id"].as_str().unwrap_or_default();
                let Some(at) = open.iter().position(|open_id| open_id == id) else {
                    return false;
                };
                open.remove(at);
            }
            _ => {}
        }
    }
    // A call with no answer is equally split: a later request would be rejected.
    open.is_empty()
}

// ---------------------------------------------------------------------------
// 1. Recovery: one bounded shrink, then a smaller request that succeeds.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_real_context_length_rejection_is_recovered_by_one_bounded_shrink() {
    let fixture = Fixture::new(
        "recover",
        vec![
            Reply::Rejected(CONTEXT_LENGTH_BODY.to_string()),
            Reply::Streamed(text_body("done after the shrink")),
        ],
        11,
    )
    .await;
    let report = fixture.run().await;
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{}",
        reason_codes(&report)
    );
    // Counted over the conversation's own requests: a compaction summary request is a
    // request too (and a ledger row, asserted below), but it is not a resend.
    assert_eq!(
        fixture.endpoint.conversation_requests(),
        2,
        "one rejected request and exactly one resend, plus {} summary request(s)",
        fixture.endpoint.requests() - fixture.endpoint.conversation_requests()
    );
    let bodies = fixture.endpoint.conversation_bodies();
    assert_eq!(bodies.len(), 2, "{bodies:?}");
    assert!(
        bodies[1].len() < bodies[0].len(),
        "the resend has to be a smaller prompt, not the same bytes again: {} -> {}",
        bodies[0].len(),
        bodies[1].len()
    );
    // …and the fold's own request is in the turn's ledger. A budget read off a ledger that
    // hides a request is not a budget (W9-SUMKEY §5-A).
    assert_eq!(
        report.model_calls as usize,
        fixture.endpoint.requests(),
        "every request the endpoint saw is a row in the turn's own ledger"
    );
    // The shrink is a durable compaction, and the record says what triggered it.
    let compaction = fixture
        .events()
        .into_iter()
        .find(|event| event.category == Category::ContextCompaction)
        .expect("the shrink wrote a context_compaction record");
    let reason = compaction.payload["reason"].as_str().unwrap_or_default();
    assert!(
        matches!(reason, "budget" | "overflow"),
        "the record states why the cut happened: {}",
        compaction.payload
    );
    // The accepted request is a legal conversation: no split pair, no orphan result.
    let resend = body_json(&bodies[1]);
    assert!(
        tool_pairs_are_intact(&resend),
        "a fold must not split a tool call from its result: {}",
        resend["messages"]
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 2. Exhaustion: bounded, honest, and countable.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn an_unrecoverable_overflow_ends_with_its_own_code_and_nothing_more_sent() {
    let fixture = Fixture::new(
        "exhaust",
        vec![
            Reply::Streamed(tool_call_body()),
            Reply::Rejected(CONTEXT_LENGTH_BODY.to_string()),
        ],
        11,
    )
    .await;
    // The bounded recovery runs out against a prompt the narrowed window cannot hold, and
    // the refusal that follows is the pair `engine.rs` pins for the same fact — the error
    // still travels back (`Err`, so a caller cannot mistake this for a normal end) **and**
    // the turn is settled, so every reader of the store learns why. Both, not either: an
    // unterminated turn is indistinguishable from a hang.
    let error = fixture
        .run_result()
        .await
        .expect_err("a prompt that does not fit the window cannot be sent");
    let detail = error.to_string();
    assert!(detail.contains("no answer fits"), "{detail}");
    // Both numbers the refusal measured against: the window the second bounded step
    // narrowed to (50% of the fixture's 14 336-token declaration) and the reserve kept out
    // of it for the answer.
    assert!(detail.contains("7168"), "{detail}");
    assert!(detail.contains("500"), "{detail}");

    // Bounded and countable: the first request (the tool call), then the rejected one, then
    // exactly one resend — the round that follows the second shrink cannot fit, so it is
    // refused locally and the endpoint never sees a fourth request. The bound is stated
    // over the conversation's own requests: a compaction summary request is a request and a
    // ledger row, but it is not a resend and must not be counted as one.
    let requests = fixture.endpoint.requests();
    let conversation = fixture.endpoint.conversation_requests();
    assert_eq!(
        conversation, 3,
        "one tool round + the rejected request + one bounded resend, and nothing after \
         the refusal, got {conversation} of {requests} request(s)"
    );
    assert!(
        requests > conversation,
        "the folds this turn had to make are requests too: {requests} in total"
    );
    // Nothing was sent for the round that could not fit. A proportional fold can issue its
    // summary request before an ordinary round, so the proof is the count above (three
    // conversation requests: the tool round, the rejected request and one bounded resend)
    // plus at least one fold request, not "the last body happens to be the summary".
    let bodies = fixture.endpoint.bodies();
    let summaries = bodies
        .iter()
        .filter(|body| is_summary_request(body))
        .count();
    assert!(
        summaries >= 1,
        "the folds this turn made issued summary requests: {} request(s) served",
        bodies.len()
    );
    assert_eq!(
        bodies.len(),
        conversation + summaries,
        "every served request is either a scripted conversation request or a fold summary"
    );

    let events = fixture.events();
    let terminal = events
        .iter()
        .find(|event| event.category == Category::TurnTerminal)
        .expect("the refused turn is settled");
    assert_eq!(
        terminal.payload["terminalState"], "failed",
        "{}",
        terminal.payload
    );
    let codes = terminal.payload["reasonCodes"].to_string();
    assert!(
        codes.contains("context_overflow_unrecoverable"),
        "a window that cannot hold its own prompt is not a harness defect: {codes}"
    );
    assert!(
        !codes.contains("internal_error"),
        "`internal_error` told the user the loop had broken: {codes}"
    );
    // The ledger accounts for exactly the requests the endpoint served — a budget read off a
    // ledger that hides a request is not a budget.
    assert_eq!(
        terminal.payload["usage"]["requests"]
            .as_array()
            .map(|rows| rows.len())
            .unwrap_or_default(),
        requests,
        "every request the endpoint saw is a row in the turn's own ledger: {}",
        terminal.payload["usage"]
    );

    // The work the turn did before it ran out of window is still durable: this refusal is
    // about the next request, not about the fact the tool already committed.
    let committed = events
        .iter()
        .find(|event| {
            event.category == Category::ToolResult
                && event.payload["operationId"]
                    .as_str()
                    .is_some_and(|id| id.starts_with("operation:t1-"))
        })
        .expect("the tool round of this turn committed a result");
    assert_eq!(
        committed.payload["outcome"], "succeeded",
        "{}",
        committed.payload
    );
    assert_eq!(
        committed.payload["pairState"], "paired",
        "{}",
        committed.payload
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 3. A 400 that is not an overflow is still a verdict, not a retry.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_plain_rejection_is_not_treated_as_an_overflow() {
    let fixture = Fixture::new(
        "plain",
        vec![Reply::Rejected(PLAIN_REJECTION_BODY.to_string())],
        11,
    )
    .await;
    let report = fixture.run().await;
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(
        report.reason_codes[0].code,
        "provider_error",
        "a 400 with nothing to shrink keeps its own verdict: {}",
        reason_codes(&report)
    );
    // One request, one verdict — counted over the conversation's own requests. The seeded
    // history no longer fits the fixture's 14 336-token window, so this turn folds once
    // before it asks anything, and that compaction summary request is a request (and a
    // ledger row) without being one of the conversation's: counting all requests here would
    // read the fold as the resend this test exists to forbid.
    let bodies = fixture.endpoint.conversation_bodies();
    assert_eq!(
        bodies.len(),
        1,
        "a rejected request that is not an overflow is never repeated: {} non-summary \
         request(s) out of {} served",
        bodies.len(),
        fixture.endpoint.requests()
    );
    // The one that went out is the request that drew the verdict; nothing follows it.
    assert!(
        body_json(&bodies[0])["messages"]
            .as_array()
            .is_some_and(|messages| !messages.is_empty()),
        "the single request is the conversation's own prompt: {}",
        bodies[0]
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 4. A shrink that cannot make the prompt smaller is not re-sent.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_shrink_that_changes_nothing_is_not_re_sent() {
    // No history to fold: the prompt is one ask plus the tool declarations, so a
    // tighter budget cannot remove anything. Re-sending those exact bytes would ask
    // the endpoint the same question it just refused.
    let fixture = Fixture::new(
        "no-fold",
        vec![Reply::Rejected(CONTEXT_LENGTH_BODY.to_string())],
        0,
    )
    .await;
    let report = fixture.run().await;
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(
        report.reason_codes[0].code,
        "context_overflow_unrecoverable",
        "{}",
        reason_codes(&report)
    );
    assert_eq!(
        fixture.endpoint.requests(),
        1,
        "identical bytes are never sent twice"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 5. The pre-send refusal delivers the work the turn already committed (R3-5).
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_prompt_that_no_longer_fits_delivers_the_work_this_turn_already_committed() {
    // R3-5: the same terminal code has two ways to be reached, and they used to deliver
    // differently. When the endpoint's last rejection exhausted the bounded recovery, the
    // turn kept `partialResultsRef` + `pendingItems`; when the prompt simply no longer fit
    // before a send — the ordinary shape of a long task that has been writing files — the
    // settlement was a bare `failed`, so the user had no entry point into what the tools
    // had already changed. Both halves are pinned here and neither replaces the other:
    //
    // * `run_turn` still returns `Err` (a caller must not read this as a normal end —
    //   `engine.rs` pins the same contract for the local refusal);
    // * the durable `turn_terminal` carries this turn's committed operation through
    //   `partialResultsRef`, and names what is still open in `pendingItems`.
    const WRITTEN: &str = "the bytes this turn wrote before the window closed";
    let fixture = Fixture::new(
        "deliver",
        vec![
            Reply::Streamed(write_call_body("note.md", WRITTEN)),
            Reply::Rejected(CONTEXT_LENGTH_BODY.to_string()),
        ],
        11,
    )
    .await;
    let error = fixture
        .run_result()
        .await
        .expect_err("a prompt that does not fit the window cannot be sent");
    let detail = error.to_string();
    assert!(detail.contains("no answer fits"), "{detail}");

    // The partial result points at work that really happened: the tool ran and the
    // workspace holds the bytes the model asked for.
    let written = std::fs::read_to_string(fixture.workspace.join("note.md"))
        .expect("the write tool of the first round ran");
    assert_eq!(written, WRITTEN);

    let events = fixture.events();
    let committed = events
        .iter()
        .find(|event| {
            event.category == Category::ToolResult
                && event.payload["operationId"]
                    .as_str()
                    .is_some_and(|id| id.starts_with("operation:t1-"))
        })
        .expect("the write round of this turn committed a result");
    assert_eq!(
        committed.payload["outcome"], "succeeded",
        "{}",
        committed.payload
    );
    let operation_id = committed.payload["operationId"]
        .as_str()
        .expect("operationId")
        .to_string();
    let result_digest = payload_digest(&committed.payload).expect("the result's own digest");

    let terminal = events
        .iter()
        .find(|event| event.category == Category::TurnTerminal)
        .expect("the refused turn is settled");
    assert_eq!(
        terminal.payload["terminalState"], "failed",
        "{}",
        terminal.payload
    );
    let codes = terminal.payload["reasonCodes"].to_string();
    assert!(
        codes.contains("context_overflow_unrecoverable"),
        "the window is still the reason: {codes}"
    );

    // `partialResultsRef` is this turn's committed operation and the digest of its durable
    // result record — the fact a reader recomputes from the row, not a summary sentence.
    let reference = &terminal.payload["partialResultsRef"];
    assert!(
        reference.is_object(),
        "a turn that wrote a file before the window closed must not settle without an \
         entry point into it: {}",
        terminal.payload
    );
    let bytes = fixture
        .store
        .get_blob(reference["digest"].as_str().expect("ref digest"))
        .expect("the partial results blob is readable");
    let facts: Value = serde_json::from_slice(&bytes).expect("the ref holds the facts array");
    let expected = format!("{operation_id}:succeeded:{result_digest}");
    assert!(
        facts.as_array().is_some_and(|facts| {
            facts
                .iter()
                .any(|fact| fact.as_str() == Some(expected.as_str()))
        }),
        "the partial result names this turn's own operation and its result digest \
         ({expected}): {facts}"
    );

    // …and the open item says why the turn stopped and what the user can do about it.
    let pending = terminal.payload["pendingItems"]
        .as_array()
        .expect("pendingItems array");
    assert!(
        !pending.is_empty(),
        "a turn that stopped before the model could answer still owes an item: {}",
        terminal.payload
    );
    assert!(
        pending.iter().any(|item| item
            .as_str()
            .is_some_and(|item| item.contains("did not fit the model's context window"))),
        "the open item names the fact that stopped the turn: {pending:?}"
    );
    // The delivery record is the same partial draft the endpoint-rejection path hands over.
    let delivery = events
        .iter()
        .find(|event| event.category == Category::Delivery)
        .expect("a partial delivery is announced");
    assert_eq!(delivery.payload["partial"], true, "{}", delivery.payload);
    assert_eq!(
        delivery.payload["pendingItems"], terminal.payload["pendingItems"],
        "delivery and terminal state the same open items"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 6. The stop checkpoint's own window is the gate's fact, not the turn's.
// ---------------------------------------------------------------------------

/// The work request is answered; the checkpoint request that follows it is refused by the
/// endpoint for length. The answer the user asked for already exists and the submission's
/// own criterion has not been judged yet, so this must not become
/// `failed · context_overflow_unrecoverable`: the gate says it could not decide, the turn
/// closes by its ordinary rules, and a declared criterion is still judged by the verifier.
#[tokio::test(flavor = "multi_thread")]
async fn a_refused_checkpoint_request_is_a_blocked_gate_not_a_failed_turn() {
    for verification in [false, true] {
        let fixture = Fixture::new(
            &format!("checkpoint-window-{verification}"),
            vec![
                Reply::Streamed(text_body("the answer already exists")),
                Reply::Rejected(CONTEXT_LENGTH_BODY.to_string()),
            ],
            0,
        )
        .await;
        let report = fixture
            .run_result_with(true, verification)
            .await
            .expect("a checkpoint that could not run does not fail the turn");

        // Exactly the two requests: the work round and the gate's own attempt. Neither is
        // re-sent — a checkpoint refusal is not an overflow recovery.
        assert_eq!(
            fixture.endpoint.requests(),
            2,
            "the work request and the checkpoint attempt, and nothing after them"
        );
        assert_eq!(report.model_calls, 2, "{report:?}");
        assert_eq!(report.answer, "the answer already exists");
        for code in &report.reason_codes {
            assert_ne!(
                code.code, "context_overflow_unrecoverable",
                "a gate that could not run is not a turn that overflowed: {:?}",
                report.reason_codes
            );
        }
        if verification {
            assert_eq!(
                report.terminal_state,
                TerminalState::Completed,
                "{report:?}"
            );
            assert_eq!(
                report.verification_verdict,
                Some(pet_kernel::event::Verdict::Verified),
                "the declared criterion still ran: {report:?}"
            );
            // Read the durable records, not the in-process report: the closed code set stays
            // closed, the gate's own downgrade is stated in the one detail there is, and
            // nothing is turned into a pending item (the work was judged and passed).
            let events = fixture.events();
            let terminal = events
                .iter()
                .find(|event| event.category == Category::TurnTerminal)
                .expect("the turn is settled");
            let codes = terminal.payload["reasonCodes"]
                .as_array()
                .expect("reasonCodes array");
            assert_eq!(codes.len(), 1, "one code, unchanged: {codes:?}");
            assert_eq!(codes[0]["code"], "completed_verified", "{codes:?}");
            let detail = codes[0]["detail"].as_str().unwrap_or_default();
            assert!(
                detail.contains("stop checkpoint") && detail.contains("refused"),
                "the detail says the gate, not the work, was refused: {detail:?}"
            );
            assert_eq!(
                terminal.payload["pendingItems"]
                    .as_array()
                    .map(Vec::len)
                    .unwrap_or(0),
                0,
                "nothing is pending: the verifier passed: {}",
                terminal.payload
            );
            let delivery = events
                .iter()
                .find(|event| event.category == Category::Delivery)
                .expect("a verified delivery");
            assert_eq!(delivery.payload["partial"], false, "{}", delivery.payload);
            assert_eq!(
                delivery.payload["pendingItems"].as_array().map(Vec::len),
                None,
                "the delivery carries no pending items: {}",
                delivery.payload
            );
            let evidence = events
                .iter()
                .filter(|event| event.category == Category::VerificationEvidence)
                .collect::<Vec<_>>();
            assert_eq!(
                evidence.len(),
                1,
                "the independent verdict is still on the record"
            );
            assert_eq!(
                terminal.payload["verificationId"], evidence[0].payload["verificationId"],
                "the terminal and the evidence name the same attempt"
            );
        } else {
            assert_eq!(
                report.terminal_state,
                TerminalState::DeliveredUnverified,
                "the answer is delivered and nothing judged it: {report:?}"
            );
            let pending = report.terminal_event.payload["pendingItems"]
                .as_array()
                .expect("pendingItems array");
            assert!(
                pending.iter().any(|item| item
                    .as_str()
                    .is_some_and(|item| item.contains("refused the stop checkpoint's own prompt"))),
                "the durable record says the gate could not decide, and why: {pending:?}"
            );
        }
        fixture.cleanup();
    }
}

/// The control for the note above: a gate that *did* decide leaves `completed_verified`
/// alone. Same turn, same verifier, a checkpoint that answers the JSON it was asked for —
/// no detail is invented, and none of the refused-gate sentence appears.
#[tokio::test(flavor = "multi_thread")]
async fn a_decided_checkpoint_leaves_the_completed_detail_alone() {
    let fixture = Fixture::new(
        "checkpoint-decided",
        vec![
            Reply::Streamed(text_body("the answer already exists")),
            Reply::Streamed(text_body(
                "{\"status\":\"done\",\"reason\":\"the goal is met\"}",
            )),
        ],
        0,
    )
    .await;
    let report = fixture
        .run_result_with(true, true)
        .await
        .expect("the turn ends");
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{report:?}"
    );
    assert_eq!(fixture.endpoint.requests(), 2);
    let events = fixture.events();
    let terminal = events
        .iter()
        .find(|event| event.category == Category::TurnTerminal)
        .expect("the turn is settled");
    let codes = terminal.payload["reasonCodes"]
        .as_array()
        .expect("reasonCodes");
    assert_eq!(codes.len(), 1, "{codes:?}");
    assert_eq!(codes[0]["code"], "completed_verified", "{codes:?}");
    assert!(
        codes[0]["detail"].is_null(),
        "a gate that decided adds nothing to the completion: {codes:?}"
    );
    fixture.cleanup();
}

/// The same refusal on the **work** request keeps the terminal it always had. The two facts
/// are told apart by which request the endpoint refused, not by how it refused.
#[tokio::test(flavor = "multi_thread")]
async fn the_same_refusal_on_a_work_request_still_fails_the_turn() {
    let fixture = Fixture::new(
        "work-window",
        vec![Reply::Rejected(CONTEXT_LENGTH_BODY.to_string())],
        0,
    )
    .await;
    let report = fixture
        .run_result_with(true, true)
        .await
        .expect("the refused round is settled");
    assert_eq!(report.terminal_state, TerminalState::Failed, "{report:?}");
    let codes = reason_codes(&report);
    assert!(
        codes.contains("context_overflow_unrecoverable"),
        "a prompt that does not fit is still the reason: {codes}"
    );
    fixture.cleanup();
}
