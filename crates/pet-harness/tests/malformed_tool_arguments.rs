//! A tool call whose arguments never became a JSON object is a **refused call**, not a
//! dead turn.
//!
//! The shape this file is about is on the record twice in one real-provider batch
//! (`evidence/45/d1-coding/runs/d1c-s2d`, `d1c-s2f`): the model put a long multi-line
//! program into `exec.run`'s `arguments` string, the streamed JSON was corrupted in
//! transit (`expected ',' or ']' at line 1 column 1233`, `trailing characters at line 1
//! column 4051`), and the turn died `failed` / `provider_error` — with 3 693 and 4 103
//! completion tokens against an 8 192-token per-request ceiling, so nothing was
//! truncated. The work was going fine; one unreadable argument string ended it.
//!
//! Upstream, two of the four references never let that happen at all:
//!
//! * `kimi-code-latest` `packages/agent-core-v2/src/tool/tool-args-parse.ts:1-21` —
//!   `parseToolCallArguments` returns `{data: {}, parseFailed: true, error}` instead of
//!   throwing, so the model sees a failed tool result and the turn continues;
//! * `zcode` `apps/zcode-cli/packages/core/src/tool/input-normalization.ts:65-85` — a
//!   JSON-normalization failure is logged and the raw input reaches the tool's own
//!   schema, which produces a tool error rather than an end of turn.
//!
//! The other two stop, and this harness deliberately keeps their *classification*
//! (`dsh` `packages/llm/llm-pi-ai/src/stream.ts:217-218` throws `MALFORMED_RESPONSE`
//! when `stopReason !== 'length'`; `dim` `crates/dim-agent-aimux/src/stream.rs:187`
//! refuses the whole message). What it does not keep is "the turn is over": the
//! difference between the provider layer's transient-class retry (which it already owns)
//! and this one is the turn state, and only the loop has it.
//!
//! So the shape here is the one `empty_response` established (D4.5-A5): bounded model
//! format recovery — at most **two** retries per class, only when nothing was dispatched,
//! nothing irreversible happened, the turn was not cancelled and the budget still has
//! room; each retry is a real request in the usage ledger; and a failure after the
//! allowance is still `provider_error` with the parser's own words on the record.
//!
//! What the retry carries is the second design decision: not the identical prompt (the
//! same bytes produce the same strategy, and the strategy is what failed) but the same
//! prompt **plus one bounded note appended at the end**. The note lands in the context's
//! dynamic tail, so the stable prefix does not move; `cache_epoch` does not move either,
//! and it would not have moved even for a note inside the prefix — the epoch is the stable
//! identity, not the message list (CACHE Task 1). The tests below assert both facts on the
//! recorded rows and on the two request bodies the endpoint actually received.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

use pet_kernel::event::{Category, EventEnvelope, TerminalState};
use pet_kernel::ports::ModelLimits;
use pet_kernel::{
    AcceptOutcome, BoxFut, CancelToken, DedupKey, Identity, IntentKind, PermissionMode, Provider,
    ProviderError, ProviderOutcome, ProviderRequest, ProviderSink,
};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnReport, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::openai::{OpenAiCompatConfig, OpenAiCompatProvider};
use pet_store::{Store, StoreOptions};

/// The first shape the real runs produced: a missing comma inside the argument array
/// (`d1c-s2d`: "expected `,` or `]` at line 1 column 1233").
const MALFORMED_ARGUMENTS: &str = r##"{"args": ["-c" "import sys; print(1)"]}"##;

/// The second shape (`d1c-s2f`: "trailing characters at line 1 column 4051"): the object
/// closes and then the stream keeps writing.
const MALFORMED_TRAILING: &str = r##"{"args": ["-c", "print(1)"]} {"extra": 1}"##;

// ---------------------------------------------------------------------------
// A loopback endpoint that answers one scripted reply per request and keeps every
// request body, so "what was re-sent" is observed at the wire, not inferred.
// ---------------------------------------------------------------------------

struct Endpoint {
    base_url: String,
    seen: Arc<AtomicUsize>,
    bodies: Arc<Mutex<Vec<String>>>,
}

impl Endpoint {
    async fn start(replies: Vec<String>) -> Endpoint {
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
                let reply = {
                    let at = index.min(queue.len().saturating_sub(1));
                    queue[at].clone()
                };
                let recorded = Arc::clone(&recorded);
                tokio::spawn(async move {
                    let Some((stream, body)) = read_request(stream).await else {
                        return;
                    };
                    recorded.lock().expect("bodies").push(body);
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

    fn bodies(&self) -> Vec<Value> {
        self.bodies
            .lock()
            .expect("bodies")
            .iter()
            .map(|body| serde_json::from_str(body).unwrap_or(Value::Null))
            .collect()
    }

    fn provider(&self, limits: ModelLimits) -> Arc<OpenAiCompatProvider> {
        let config = OpenAiCompatConfig::new(&self.base_url, "loopback-model", limits);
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

async fn serve(mut stream: TcpStream, body: String) {
    let response = format!(
        "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\n\
         Connection: close\r\n\r\n{}",
        body.len(),
        body
    );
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
        "id": "chatcmpl-m9",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": text},
                     "finish_reason": "stop"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
    });
    let mut body = sse(&chunk);
    body.push_str("data: [DONE]\n\n");
    body
}

/// One completed call whose `arguments` string is not a JSON object.
fn malformed_call_body(wire_name: &str, arguments: &str) -> String {
    let call = json!({
        "id": "chatcmpl-m9",
        "object": "chat.completion.chunk",
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "tool_calls": [{
                "index": 0,
                "id": "call_1",
                "type": "function",
                "function": {"name": wire_name, "arguments": arguments},
            }]},
        }],
    });
    let finish = json!({
        "id": "chatcmpl-m9",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    });
    let mut body = sse(&call);
    body.push_str(&sse(&finish));
    body.push_str("data: [DONE]\n\n");
    body
}

/// One read-only call, so a turn can have dispatched something before the corruption.
fn list_call_body() -> String {
    let call = json!({
        "id": "chatcmpl-m9",
        "object": "chat.completion.chunk",
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "tool_calls": [{
                "index": 0,
                "id": "call_0",
                "type": "function",
                "function": {"name": "fs_list", "arguments": json!({"path": "."}).to_string()},
            }]},
        }],
    });
    let finish = json!({
        "id": "chatcmpl-m9",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    });
    let mut body = sse(&call);
    body.push_str(&sse(&finish));
    body.push_str("data: [DONE]\n\n");
    body
}

/// The real adapter with one deterministic act added: the turn is cancelled *after* the
/// adapter has produced its failure and before the loop reads the token.
///
/// The gate under test reads `self.cancelled()` at the instant it decides, which a
/// cancellation landing mid-stream cannot be scheduled against — and a provider that
/// observes its own token turns the stream into `ProviderErrorClass::Cancelled`, which
/// never reaches this gate at all. Cancelling here is the only way the branch the
/// counterexample is about can be reached deterministically.
struct CancelAfterStream {
    inner: Arc<OpenAiCompatProvider>,
    cancel: CancelToken,
}

impl Provider for CancelAfterStream {
    fn provider_id(&self) -> &str {
        self.inner.provider_id()
    }

    fn default_model_id(&self) -> &str {
        self.inner.default_model_id()
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        self.inner.model_limits()
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            let outcome = self.inner.stream(request, sink, cancel).await;
            if outcome.is_err() {
                self.cancel
                    .cancel("operator", "malformed_tool_arguments-test");
            }
            outcome
        })
    }
}

// ---------------------------------------------------------------------------
// Fixture: a real store, a real workspace, and the loopback model.
// ---------------------------------------------------------------------------

const WINDOW: ModelLimits = ModelLimits {
    context_window: 128_000,
    max_output_tokens: 8_192,
};

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    endpoint: Endpoint,
    cancel: CancelToken,
    identity: Identity,
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

impl Fixture {
    async fn new(label: &str, replies: Vec<String>) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-malformed-call-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:malformed",
            1,
        ))
        .expect("store opens");
        let cancel = CancelToken::new();
        Fixture {
            endpoint: Endpoint::start(replies).await,
            root,
            workspace,
            store,
            cancel,
            identity: Identity::new(
                "profile:test",
                "instance:malformed",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
        }
    }

    async fn run(&self, tweak: impl FnOnce(&mut LoopConfig)) -> TurnReport {
        self.run_with(self.endpoint.provider(WINDOW), tweak).await
    }

    async fn run_with(
        &self,
        provider: Arc<dyn Provider>,
        tweak: impl FnOnce(&mut LoopConfig),
    ) -> TurnReport {
        let text = "make the report name its own inputs";
        let argv: Vec<String> = if cfg!(windows) {
            ["cmd", "/c", "exit 0"]
        } else {
            ["sh", "-c", "exit 0"]
        }
        .iter()
        .map(|part| part.to_string())
        .collect();
        let payload = json!({
            "text": text,
            "verification": {"command": argv, "cwd": display(&self.workspace),
                             "expectExitCode": 0},
        });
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
            content: text.to_string(),
            // A submission with no criterion cannot complete (`verification_inconclusive`),
            // so every case here declares one that passes: the question these tests ask is
            // what happens to the *malformed call*, not whether a turn may complete.
            verification: Some(pet_kernel::VerifySpec {
                mode: pet_kernel::VerifyMode::Command,
                command: argv,
                cwd: self.workspace.clone(),
                expect_exit_code: 0,
                expect_file: None,
                expect_digest: None,
                artifacts: Vec::new(),
            }),
            attachments: Vec::new(),
        };
        let mut config = LoopConfig {
            provider_id: "loopback-model".to_string(),
            model_id: "loopback-model".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        };
        config.budget.max_tokens = None;
        tweak(&mut config);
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
            .run_turn(
                request,
                TurnControl {
                    cancel: self.cancel.clone(),
                    display: Arc::new(NullDisplay),
                    approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                    steering: Arc::new(SharedSteering::new()),
                },
            )
            .await
            .expect("the turn runs")
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
    }

    fn tool_calls(&self) -> usize {
        self.events()
            .into_iter()
            .filter(|event| event.category == Category::ToolCall)
            .count()
    }

    /// The notes the loop wrote back to the model inside this turn, by `submissionId`
    /// prefix: a user intent that no human sent has to say so in its own id.
    fn notes(&self) -> Vec<Value> {
        self.events()
            .into_iter()
            .filter(|event| event.category == Category::UserIntent)
            .map(|event| event.payload)
            .filter(|payload| {
                payload
                    .get("submissionId")
                    .and_then(Value::as_str)
                    .is_some_and(|id| id.contains("malformed-tool-call"))
            })
            .collect()
    }

    fn cleanup(self) {
        drop(self.store);
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

fn reason_text(report: &TurnReport) -> String {
    report
        .reason_codes
        .iter()
        .map(|code| format!("{}: {}", code.code, code.detail.clone().unwrap_or_default()))
        .collect::<Vec<_>>()
        .join(" | ")
}

// ---------------------------------------------------------------------------
// The failure this fixes: one unreadable argument string used to end the turn.
// ---------------------------------------------------------------------------

/// One bounded retry, and the turn keeps going.
///
/// Against the code before this change the first two assertions fail with
/// `left: 1, right: 2` (the endpoint saw one request) and `left: Failed, right: Completed`
/// (the turn ended `provider_error`), which is exactly the reported defect.
#[tokio::test(flavor = "multi_thread")]
async fn a_malformed_call_gets_one_bounded_retry_and_the_turn_survives() {
    let fixture = Fixture::new(
        "retry",
        vec![
            malformed_call_body("exec_run", MALFORMED_ARGUMENTS),
            text_body("the report now names its own inputs"),
        ],
    )
    .await;
    let report = fixture
        .run(|config| config.budget.max_model_requests = Some(8))
        .await;

    assert_eq!(
        fixture.endpoint.requests(),
        2,
        "the malformed answer is asked again once: {:?}",
        reason_text(&report)
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "one unreadable argument string is not the end of the turn: {:?}",
        reason_text(&report)
    );
    assert_eq!(report.answer, "the report now names its own inputs");
    assert!(
        report
            .reason_codes
            .iter()
            .any(|code| code.code == "completed_verified"),
        "the recovered turn is completed and verified: {:?}",
        reason_text(&report)
    );
    assert!(
        report
            .reason_codes
            .iter()
            .all(|code| code.code != "provider_error"),
        "the recovered turn carries no provider_error: {:?}",
        reason_text(&report)
    );

    // The retry is a real row in the turn's own ledger, not a hidden second attempt.
    assert_eq!(
        report.request_usage.len(),
        2,
        "the retry is booked like any other request"
    );
    assert_eq!(report.model_calls, 2);
    fixture.cleanup();
}

/// Zero tool dispatch, on the round that failed and on the retry that followed: the
/// unparsable call never becomes a call.
#[tokio::test(flavor = "multi_thread")]
async fn the_unparsable_call_is_never_dispatched() {
    let fixture = Fixture::new(
        "no-dispatch",
        vec![
            malformed_call_body("exec_run", MALFORMED_ARGUMENTS),
            text_body("answered instead of executing"),
        ],
    )
    .await;
    let report = fixture
        .run(|config| config.budget.max_model_requests = Some(8))
        .await;

    assert_eq!(
        fixture.tool_calls(),
        0,
        "no tool_call record exists for an argument string that does not parse"
    );
    assert_eq!(report.tool_executions, 0);
    fixture.cleanup();
}

/// The retry carries one bounded note, appended — and the request before it is
/// byte-identical, so the stable prefix and the cache epoch do not move.
#[tokio::test(flavor = "multi_thread")]
async fn the_retry_appends_one_bounded_note_and_keeps_the_prefix_intact() {
    let fixture = Fixture::new(
        "note",
        vec![
            malformed_call_body("exec_run", MALFORMED_ARGUMENTS),
            text_body("written to a file instead"),
        ],
    )
    .await;
    let report = fixture
        .run(|config| config.budget.max_model_requests = Some(8))
        .await;

    let notes = fixture.notes();
    assert_eq!(notes.len(), 1, "exactly one note: {:?}", notes);
    let submission = notes[0]["submissionId"].as_str().unwrap_or_default();
    assert!(
        submission.contains("malformed-tool-call-1"),
        "the note says which retry it is: {submission}"
    );
    assert_eq!(
        notes[0]["intentKind"].as_str(),
        Some("steering"),
        "machine-written note uses existing closed-enum steering kind without widening it"
    );
    assert_eq!(notes[0]["sourceKind"].as_str(), Some("integration"));
    assert_eq!(
        notes[0]["applicationSource"]["machine"]["subtype"].as_str(),
        Some("malformed-tool-call")
    );

    // The note text is the contract the model reads: it names the problem and one
    // concrete remedy, and it is bounded.
    let content = report_note_text(&fixture).expect("the note's body is reachable");
    assert!(
        content.contains("not valid JSON") || content.contains("not a JSON object"),
        "the note names the problem: {content}"
    );
    assert!(
        content.contains("fs.write"),
        "the note names the remedy that exists here: {content}"
    );
    assert!(
        content.len() <= 1_200,
        "the note is bounded, not a second prompt: {} bytes",
        content.len()
    );

    // The stable prefix: the second request's messages start with exactly the first
    // request's messages, and the note is the only thing added.
    let bodies = fixture.endpoint.bodies();
    assert_eq!(bodies.len(), 2);
    let first = bodies[0]["messages"]
        .as_array()
        .cloned()
        .unwrap_or_default();
    let second = bodies[1]["messages"]
        .as_array()
        .cloned()
        .unwrap_or_default();
    assert!(first.len() < second.len(), "the retry adds a message");
    // **The ephemeral tail is not part of the conversation.** The environment line (P2-3)
    // and the live context background message are anchored at the position where they first
    // appeared, and a later change appends another background entry there or at the tail;
    // the note is an ordinary conversation message. What the cache actually rests on is the
    // assembled conversation, and that is what this asserts: every message the first request
    // carried is re-sent unchanged, exactly one message (the note) is added, and both
    // requests still carry the same live background message at the same anchored position.
    let body = |messages: &[serde_json::Value]| -> Vec<serde_json::Value> {
        messages
            .iter()
            .filter(|message| {
                let text = message["content"].as_str().unwrap_or_default();
                !text.starts_with("[environment]")
                    && !text.starts_with(pet_context::LIVE_BACKGROUND_NOTE)
            })
            .cloned()
            .collect()
    };
    let live_content = |messages: &[serde_json::Value]| -> Vec<String> {
        messages
            .iter()
            .filter_map(|message| message["content"].as_str())
            .filter(|text| text.starts_with(pet_context::LIVE_BACKGROUND_NOTE))
            .map(str::to_string)
            .collect()
    };
    let first_live = live_content(&first);
    let second_live = live_content(&second);
    assert_eq!(
        first_live.len(),
        1,
        "the first request carries exactly one live background message: {first:?}"
    );
    assert_eq!(
        second_live.len(),
        1,
        "the retry carries exactly one live background message: {second:?}"
    );
    assert_eq!(
        first_live[0], second_live[0],
        "the live background message is re-sent verbatim on the retry"
    );
    let live_at = |messages: &[serde_json::Value]| -> usize {
        messages
            .iter()
            .position(|message| {
                message["content"]
                    .as_str()
                    .is_some_and(|text| text.starts_with(pet_context::LIVE_BACKGROUND_NOTE))
            })
            .expect("exactly one live background message was found")
    };
    assert_eq!(
        live_at(&first),
        live_at(&second),
        "the live background message keeps its anchored position on the retry: \
         first={first:?} retry={second:?}"
    );
    let first_body = body(&first);
    let second_body = body(&second);
    assert!(
        first.len() > first_body.len(),
        "this fixture runs with the environment tail on, or the subtraction below proves \
         nothing: {first:?}"
    );
    assert_eq!(
        second_body[..first_body.len()],
        first_body[..],
        "every message the first request carried is re-sent unchanged: the cache prefix is \
         the same bytes"
    );
    assert!(
        second_body[first_body.len()..]
            .iter()
            .any(|message| message["content"]
                .as_str()
                .is_some_and(|text| text.contains("fs.write"))),
        "the one added message is the note: {:?}",
        &second_body[first_body.len()..]
    );

    // The epoch is the prefix digest the loop books: it must not move.
    assert_eq!(
        report.request_usage[0].epoch_id, report.request_usage[1].epoch_id,
        "the note lands in the dynamic tail, so the cache epoch is unchanged"
    );
    assert!(
        report.request_usage[1].cache.prefix_epoch_unchanged,
        "the loop's own row says the prefix did not move: {:?}",
        report.request_usage[1].cache
    );
    fixture.cleanup();
}

/// Reads the note body back out of the store, by its content reference.
fn report_note_text(fixture: &Fixture) -> Option<String> {
    let note = fixture.notes().into_iter().next()?;
    let digest = note["contentRef"]["digest"].as_str()?;
    let bytes = fixture.store.get_blob(digest).ok()?;
    Some(String::from_utf8_lossy(&bytes).to_string())
}

// ---------------------------------------------------------------------------
// A tool already ran: the malformed answer is still asked again once.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_malformed_call_after_a_tool_ran_is_still_retried_with_a_note() {
    let fixture = Fixture::new(
        "after-tool",
        vec![
            list_call_body(),
            malformed_call_body("exec_run", MALFORMED_ARGUMENTS),
            text_body("the report now names its own inputs"),
        ],
    )
    .await;
    let report = fixture
        .run(|config| config.budget.max_model_requests = Some(8))
        .await;

    assert_eq!(
        fixture.endpoint.requests(),
        3,
        "the read ran, the unreadable answer was asked again once, the third reply answered: {}",
        reason_text(&report)
    );
    assert_eq!(report.tool_executions, 1);
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "one unreadable argument string is not the end of a long turn: {}",
        reason_text(&report)
    );
    assert_eq!(report.answer, "the report now names its own inputs");
    assert!(
        report
            .reason_codes
            .iter()
            .all(|code| code.code != "provider_error"),
        "the recovered turn carries no provider_error: {:?}",
        reason_text(&report)
    );
    assert_eq!(
        fixture.notes().len(),
        1,
        "one bounded note accompanies the re-ask: {:?}",
        fixture.notes()
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// Counterexample ②: a ceiling already spent, in both dimensions.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_malformed_call_at_the_request_ceiling_is_not_retried() {
    let fixture = Fixture::new(
        "request-ceiling",
        vec![
            malformed_call_body("exec_run", MALFORMED_ARGUMENTS),
            text_body("this reply must never be asked for"),
        ],
    )
    .await;
    let report = fixture
        .run(|config| config.budget.max_model_requests = Some(1))
        .await;

    assert_eq!(
        fixture.endpoint.requests(),
        1,
        "the request ceiling leaves no room: {:?}",
        reason_text(&report)
    );
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(report.reason_codes[0].code, "provider_error");
    assert!(
        reason_text(&report).contains("request budget"),
        "the refusal names the ceiling: {}",
        reason_text(&report)
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_malformed_call_with_the_token_budget_spent_is_not_retried() {
    let fixture = Fixture::new(
        "token-ceiling",
        vec![
            malformed_call_body("exec_run", MALFORMED_ARGUMENTS),
            text_body("this reply must never be asked for"),
        ],
    )
    .await;
    let report = fixture
        .run(|config| {
            config.budget.max_model_requests = Some(8);
            config.budget.max_tokens = Some(1);
        })
        .await;

    assert_eq!(
        fixture.endpoint.requests(),
        1,
        "the token gate is already over: {:?}",
        reason_text(&report)
    );
    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert!(
        reason_text(&report).contains("budget_tokens"),
        "the refusal names the dimension that ran out: {}",
        reason_text(&report)
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// Counterexample ③: cancelled while the malformed answer was in flight.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_cancelled_turn_is_not_retried() {
    // The malformed answer really arrives (the endpoint serves it and counts the
    // request); the turn is cancelled between the adapter returning its failure and the
    // loop deciding. Nothing further may be sent, and the record has to say why.
    let fixture = Fixture::new(
        "cancelled",
        vec![
            malformed_call_body("exec_run", MALFORMED_ARGUMENTS),
            text_body("this reply must never be asked for"),
        ],
    )
    .await;
    let provider: Arc<dyn Provider> = Arc::new(CancelAfterStream {
        inner: fixture.endpoint.provider(WINDOW),
        cancel: fixture.cancel.clone(),
    });
    let report = fixture
        .run_with(provider, |config| {
            config.budget.max_model_requests = Some(8)
        })
        .await;

    assert_eq!(
        fixture.endpoint.requests(),
        1,
        "a cancelled turn sends nothing further: {:?}",
        reason_text(&report)
    );
    assert!(
        reason_text(&report).contains("cancelled"),
        "the refusal says the turn was cancelled: {}",
        reason_text(&report)
    );
    assert!(
        fixture.notes().is_empty(),
        "no note was written, because no retry was issued"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// Counterexample ④: the retry is malformed too — the failure is not laundered.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_third_malformed_call_still_ends_the_turn_as_provider_error() {
    let fixture = Fixture::new(
        "still-fails",
        vec![
            malformed_call_body("exec_run", MALFORMED_ARGUMENTS),
            malformed_call_body("exec_run", MALFORMED_TRAILING),
            malformed_call_body("exec_run", MALFORMED_TRAILING),
            text_body("this reply must never be asked for"),
        ],
    )
    .await;
    let report = fixture
        .run(|config| config.budget.max_model_requests = Some(8))
        .await;

    assert_eq!(
        fixture.endpoint.requests(),
        3,
        "the original request plus two bounded retries: {:?}",
        reason_text(&report)
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "a third unreadable answer is still a failure"
    );
    assert_eq!(report.reason_codes[0].code, "provider_error");
    let detail = reason_text(&report);
    assert!(
        detail.contains("arguments never completed a JSON object"),
        "the parser's own words survive to the record: {detail}"
    );
    assert!(
        detail.contains("trailing characters"),
        "the latest failure's own reason is the one reported: {detail}"
    );
    assert!(
        detail.contains("print(1)"),
        "the received text survives to the record, bounded: {detail}"
    );
    assert!(
        detail.contains("2 retries were already issued"),
        "the record says the retry allowance was spent: {detail}"
    );
    assert_eq!(fixture.tool_calls(), 0, "no unreadable call was dispatched");
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// Regression: a well-formed round sequence is untouched.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_well_formed_round_sequence_makes_exactly_the_requests_it_needs() {
    let fixture = Fixture::new(
        "unchanged",
        vec![list_call_body(), text_body("listed the workspace")],
    )
    .await;
    let report = fixture
        .run(|config| config.budget.max_model_requests = Some(8))
        .await;

    assert_eq!(
        fixture.endpoint.requests(),
        2,
        "one call round and one answer: no note, no extra request"
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        reason_text(&report)
    );
    assert_eq!(report.answer, "listed the workspace");
    assert!(
        report
            .reason_codes
            .iter()
            .any(|code| code.code == "completed_verified"),
        "{:?}",
        reason_text(&report)
    );
    assert_eq!(fixture.tool_calls(), 1);
    assert_eq!(report.tool_executions, 1);
    assert!(
        fixture.notes().is_empty(),
        "a well-formed call writes no note"
    );
    assert_eq!(report.request_usage.len(), 2);
    fixture.cleanup();
}
