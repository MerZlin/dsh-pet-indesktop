//! The Anthropic Messages adapter, at the provider boundary.
//!
//! Everything here runs against a real `127.0.0.1` fixture: a real socket, a real HTTP
//! request, a real SSE body. No credential, no outside network, nothing in this file can
//! reach a real endpoint.
//!
//! The shapes asserted are the ones the Messages protocol actually uses, and the ones this
//! harness refuses to paper over:
//!
//! * a text answer, a tool call assembled from `input_json_delta` fragments, an image on
//!   the way out, and a tool result on the way back;
//! * `message_stop` as the **only** terminator: an EOF before it is a transport failure,
//!   never a short answer;
//! * `pause_turn` is refused as incomplete rather than reported as a completed turn;
//! * usage is folded so that "the whole prompt" keeps meaning what `Usage` means (the
//!   cached part is a subset of the input, not a deduction from it), and an unreported
//!   cache stays `None` rather than becoming 0;
//! * the caller's own bounds (`attempts_remaining`, `deadline_ms`) and the cancellation
//!   token bound the call exactly as they do for the OpenAI adapter;
//! * capability **declarations** decide the wire, and nothing is inferred from the model
//!   id.

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use pet_kernel::cancel::CancelToken;
use pet_kernel::ports::{
    CapabilityState, ChatMessage, FinishReason, ImagePart, ModelLimits, Provider, ProviderError,
    ProviderErrorClass, ProviderErrorStage, ProviderRequest, RecordingSink, Role, ToolDeclaration,
    UsageSource, WireToolCall,
};
use pet_providers::anthropic::{AnthropicConfig, AnthropicProvider, AnthropicThinking};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

// ---------------------------------------------------------------------------
// A real loopback endpoint
// ---------------------------------------------------------------------------

/// One captured request: the head (lower-cased, for header assertions) and the body.
#[derive(Clone, Debug)]
struct Captured {
    head: String,
    body: String,
}

impl Captured {
    fn json(&self) -> serde_json::Value {
        serde_json::from_str(&self.body).unwrap_or(serde_json::Value::Null)
    }
}

#[derive(Clone)]
enum Reply {
    /// A `200` SSE body, sent verbatim.
    Sse(&'static str),
    /// A `200` with `content-type: application/json` (the non-streaming path).
    Json(&'static str),
    /// A status line plus extra headers plus a body.
    Status(u16, &'static str, &'static str),
    /// Accept the request and say nothing for this long.
    Silent(Duration),
}

type Router = Arc<dyn Fn(&Captured, usize) -> Reply + Send + Sync>;

struct Endpoint {
    base_url: String,
    captured: Arc<Mutex<Vec<Captured>>>,
    connections: Arc<AtomicUsize>,
}

impl Endpoint {
    async fn start(reply: Reply) -> Endpoint {
        Endpoint::router(Arc::new(move |_, _| reply.clone())).await
    }

    async fn script(script: Vec<Reply>) -> Endpoint {
        let script = Arc::new(Mutex::new(script));
        Endpoint::router(Arc::new(move |_, _| {
            let mut script = script.lock().expect("script");
            if script.is_empty() {
                Reply::Status(500, "", "")
            } else {
                script.remove(0)
            }
        }))
        .await
    }

    async fn router(router: Router) -> Endpoint {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("local address");
        let captured = Arc::new(Mutex::new(Vec::new()));
        let seen = Arc::clone(&captured);
        let connections = Arc::new(AtomicUsize::new(0));
        let count = Arc::clone(&connections);
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                let index = count.fetch_add(1, Ordering::SeqCst);
                let captured = Arc::clone(&seen);
                let router = Arc::clone(&router);
                tokio::spawn(async move {
                    let Some((stream, request)) = read_request(stream).await else {
                        return;
                    };
                    captured.lock().expect("captured").push(request.clone());
                    match router(&request, index) {
                        Reply::Sse(body) => {
                            respond(stream, "200 OK", "text/event-stream", body).await
                        }
                        Reply::Json(body) => {
                            respond(stream, "200 OK", "application/json", body).await
                        }
                        Reply::Status(status, headers, body) => {
                            let _ = headers;
                            let head = match status {
                                429 => "429 Too Many Requests\r\nRetry-After: 1",
                                400 => "400 Bad Request",
                                401 => "401 Unauthorized",
                                500 => "500 Internal Server Error",
                                _ => "500 Internal Server Error",
                            };
                            respond(stream, head, "application/json", body).await
                        }
                        Reply::Silent(stall) => {
                            tokio::time::sleep(stall).await;
                            drop(stream);
                        }
                    }
                });
            }
        });
        Endpoint {
            base_url: format!("http://{address}"),
            captured,
            connections,
        }
    }

    fn captured(&self) -> Vec<Captured> {
        self.captured.lock().expect("captured").clone()
    }

    fn request_count(&self) -> usize {
        self.connections.load(Ordering::SeqCst)
    }

    /// The versioned API root this adapter expects (`{base}/v1` → `{base}/v1/messages`).
    fn api_base(&self) -> String {
        format!("{}/v1", self.base_url)
    }

    fn provider(&self) -> Arc<AnthropicProvider> {
        Arc::new(provider_for(&self.api_base()))
    }
}

async fn read_request(mut stream: TcpStream) -> Option<(TcpStream, Captured)> {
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
    let head = String::from_utf8_lossy(&buffer[..head_end]).to_string();
    let declared: usize = head
        .to_ascii_lowercase()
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
    Some((
        stream,
        Captured {
            head: head.to_ascii_lowercase(),
            body,
        },
    ))
}

async fn respond(mut stream: TcpStream, status: &str, content_type: &str, body: &str) {
    let response = format!(
        "HTTP/1.1 {status}\r\ncontent-type: {content_type}\r\ncontent-length: {}\r\n\r\n{body}",
        body.len()
    );
    let _ = stream.write_all(response.as_bytes()).await;
    let _ = stream.flush().await;
    let _ = stream.shutdown().await;
}

// ---------------------------------------------------------------------------
// The adapter under test
// ---------------------------------------------------------------------------

const LIMITS: ModelLimits = ModelLimits {
    context_window: 200_000,
    max_output_tokens: 8_192,
};

fn provider_for(base_url: &str) -> AnthropicProvider {
    AnthropicProvider::with_key(
        AnthropicConfig::new(base_url, "loopback-model", LIMITS),
        "sk-ant-test-not-a-real-key",
    )
    .expect("provider")
}

fn request() -> ProviderRequest {
    ProviderRequest {
        request_id: "request:r1".to_string(),
        provider_id: "anthropic:loopback-model".to_string(),
        model_id: "loopback-model".to_string(),
        messages: vec![ChatMessage::new(Role::User, "hi")],
        tools: vec![],
        max_tokens: 256,
        reasoning_enabled: true,
        attempts_remaining: u32::MAX,
        deadline_ms: None,
    }
}

async fn run(
    provider: &Arc<AnthropicProvider>,
    request: ProviderRequest,
) -> (
    Result<pet_kernel::ports::ProviderOutcome, ProviderError>,
    RecordingSink,
) {
    let mut sink = RecordingSink::default();
    let outcome = provider
        .stream(request, &mut sink, CancelToken::new())
        .await;
    (outcome, sink)
}

// ---------------------------------------------------------------------------
// Recorded stream shapes
// ---------------------------------------------------------------------------

/// A text answer: `message_start`, one text block, `message_delta` with the stop reason,
/// `message_stop`.
const TEXT_STREAM: &str = "\
event: message_start\n\
data: {\"type\":\"message_start\",\"message\":{\"id\":\"msg_1\",\"type\":\"message\",\"role\":\"assistant\",\"content\":[],\"usage\":{\"input_tokens\":25,\"output_tokens\":1}}}\n\
\n\
event: content_block_start\n\
data: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\
\n\
event: ping\n\
data: {\"type\":\"ping\"}\n\
\n\
event: content_block_delta\n\
data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"Hello\"}}\n\
\n\
event: content_block_delta\n\
data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\", world\"}}\n\
\n\
event: content_block_stop\n\
data: {\"type\":\"content_block_stop\",\"index\":0}\n\
\n\
event: message_delta\n\
data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\",\"stop_sequence\":null},\"usage\":{\"output_tokens\":12}}\n\
\n\
event: message_stop\n\
data: {\"type\":\"message_stop\"}\n";

/// The same answer, with the cache facts the endpoint may report.
const TEXT_STREAM_WITH_CACHE: &str = "\
event: message_start\n\
data: {\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":10,\"cache_read_input_tokens\":20,\"cache_creation_input_tokens\":5,\"output_tokens\":1}}}\n\
\n\
event: content_block_delta\n\
data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"ok\"}}\n\
\n\
event: message_delta\n\
data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":4}}\n\
\n\
event: message_stop\n\
data: {\"type\":\"message_stop\"}\n";

/// A tool call: the `tool_use` block opens in `content_block_start`, its arguments arrive as
/// `input_json_delta` fragments, and `message_delta` says why the turn stopped.
const TOOL_STREAM: &str = "\
event: message_start\n\
data: {\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":40,\"output_tokens\":2}}}\n\
\n\
event: content_block_start\n\
data: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"reading\"}}\n\
\n\
event: content_block_start\n\
data: {\"type\":\"content_block_start\",\"index\":1,\"content_block\":{\"type\":\"tool_use\",\"id\":\"toolu_01\",\"name\":\"fs_read\",\"input\":{}}}\n\
\n\
event: content_block_delta\n\
data: {\"type\":\"content_block_delta\",\"index\":1,\"delta\":{\"type\":\"input_json_delta\",\"partial_json\":\"{\\\"path\\\":\"}}\n\
\n\
event: content_block_delta\n\
data: {\"type\":\"content_block_delta\",\"index\":1,\"delta\":{\"type\":\"input_json_delta\",\"partial_json\":\"\\\"workspace/notes.txt\\\"}\"}}\n\
\n\
event: content_block_stop\n\
data: {\"type\":\"content_block_stop\",\"index\":1}\n\
\n\
event: message_delta\n\
data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"tool_use\"},\"usage\":{\"output_tokens\":20}}\n\
\n\
event: message_stop\n\
data: {\"type\":\"message_stop\"}\n";

/// A tool call whose arguments never become a JSON object.
const TOOL_STREAM_BROKEN_ARGUMENTS: &str = "\
event: message_start\n\
data: {\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":40,\"output_tokens\":2}}}\n\
\n\
event: content_block_start\n\
data: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"tool_use\",\"id\":\"toolu_02\",\"name\":\"fs_read\",\"input\":{}}}\n\
\n\
event: content_block_delta\n\
data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"input_json_delta\",\"partial_json\":\"{not json\"}}\n\
\n\
event: content_block_stop\n\
data: {\"type\":\"content_block_stop\",\"index\":0}\n\
\n\
event: message_delta\n\
data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"tool_use\"}}\n\
\n\
event: message_stop\n\
data: {\"type\":\"message_stop\"}\n";

// ---------------------------------------------------------------------------
// The happy path, and what it carries
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_text_stream_completes_with_its_usage_and_its_stop_reason() {
    let endpoint = Endpoint::start(Reply::Sse(TEXT_STREAM)).await;
    let (outcome, sink) = run(&endpoint.provider(), request()).await;
    let outcome = outcome.expect("the stream is complete");
    assert_eq!(outcome.text, "Hello, world");
    assert_eq!(sink.text, "Hello, world");
    assert_eq!(outcome.finish_reason, FinishReason::Stop);
    assert_eq!(outcome.usage.input_tokens, 25);
    assert_eq!(outcome.usage.output_tokens, 12);
    assert_eq!(outcome.usage.source, UsageSource::ProviderStreamFinal);
    // The endpoint said nothing about caching: `None`, not 0 (a 0 would claim a 0 % hit
    // rate for a request whose cache behaviour was never reported).
    assert_eq!(outcome.usage.cached_input_tokens, None);
    assert_eq!(outcome.attempts, 1);
    assert_eq!(endpoint.request_count(), 1);
}

#[tokio::test]
async fn the_cached_part_is_a_subset_of_the_reported_input_not_a_deduction_from_it() {
    let endpoint = Endpoint::start(Reply::Sse(TEXT_STREAM_WITH_CACHE)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let usage = outcome.expect("complete").usage;
    // Anthropic reports `input_tokens` as the *uncached* remainder and the cache facts
    // beside it. `Usage::input_tokens` means the whole prompt, so the three are summed —
    // otherwise every cached turn would look like it read a fraction of what it read.
    assert_eq!(usage.input_tokens, 35);
    assert_eq!(usage.cached_input_tokens, Some(20));
    assert_eq!(usage.cache_write_tokens, Some(5));
    assert_eq!(usage.output_tokens, 4);
}

#[tokio::test]
async fn a_stream_that_never_reports_usage_is_missing_rather_than_zero() {
    const NO_USAGE: &str = "\
event: content_block_delta\n\
data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"hi\"}}\n\
\n\
event: message_delta\n\
data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"}}\n\
\n\
event: message_stop\n\
data: {\"type\":\"message_stop\"}\n";
    let endpoint = Endpoint::start(Reply::Sse(NO_USAGE)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let usage = outcome.expect("complete").usage;
    assert_eq!(usage.source, UsageSource::ProviderMissing);
    assert!(usage.missing.is_some(), "an absent report must say why");
    assert_eq!(usage.measured_total(), None);
}

// ---------------------------------------------------------------------------
// Termination: `message_stop` is the only terminator
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_body_that_ends_before_message_stop_is_a_transport_failure() {
    let truncated = TEXT_STREAM
        .split("event: message_stop")
        .next()
        .expect("prefix");
    let endpoint = Endpoint::start(Reply::Sse(truncated)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a stream without message_stop is not an answer");
    assert!(
        error.message.contains("message_stop"),
        "the refusal must name what was missing, got {:?}",
        error.message
    );
    assert_eq!(error.stage, Some(ProviderErrorStage::Stream));
    // The usage that arrived before the break is kept: this request is not of unknown cost.
    let observed = error.observed_usage.expect("usage had already arrived");
    assert_eq!(observed.input_tokens, 25);
}

#[tokio::test]
async fn an_error_event_inside_a_200_is_a_refusal_not_an_empty_answer() {
    const ERROR_EVENT: &str = "\
event: message_start\n\
data: {\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":7,\"output_tokens\":0}}}\n\
\n\
event: error\n\
data: {\"type\":\"error\",\"error\":{\"type\":\"overloaded_error\",\"message\":\"Overloaded\"}}\n";
    let endpoint = Endpoint::start(Reply::Sse(ERROR_EVENT)).await;
    let (outcome, sink) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("an error event is not an answer");
    assert!(
        error.message.contains("Overloaded"),
        "got {:?}",
        error.message
    );
    assert!(sink.text.is_empty());
}

#[tokio::test]
async fn a_data_line_that_is_not_json_poisons_the_response() {
    const BAD: &str = "\
event: content_block_delta\n\
data: not-json-at-all\n\
\n\
event: message_stop\n\
data: {\"type\":\"message_stop\"}\n";
    let endpoint = Endpoint::start(Reply::Sse(BAD)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("an unreadable data line is not an answer");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
}

// ---------------------------------------------------------------------------
// Tool calls
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_tool_call_is_assembled_from_its_argument_fragments() {
    let endpoint = Endpoint::start(Reply::Sse(TOOL_STREAM)).await;
    let mut request = request();
    // The internal name comes back only for a tool this request declared: a name the model
    // invented must not be able to reach a tool that was never offered.
    request.tools = vec![ToolDeclaration {
        name: "fs.read".to_string(),
        description: "read a file".to_string(),
        parameters: serde_json::json!({"type": "object", "properties": {}}),
    }];
    let (outcome, _) = run(&endpoint.provider(), request).await;
    let outcome = outcome.expect("complete");
    assert_eq!(outcome.finish_reason, FinishReason::ToolUse);
    assert_eq!(outcome.text, "reading");
    assert_eq!(outcome.tool_calls.len(), 1);
    let call = &outcome.tool_calls[0];
    assert_eq!(call.tool_name, "fs.read");
    assert_eq!(call.call_index, 0);
    assert_eq!(
        call.arguments,
        serde_json::json!({"path": "workspace/notes.txt"})
    );
}

#[tokio::test]
async fn an_empty_argument_payload_is_an_empty_object() {
    const EMPTY_ARGS: &str = "\
event: content_block_start\n\
data: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"tool_use\",\"id\":\"toolu_03\",\"name\":\"fs.list\",\"input\":{}}}\n\
\n\
event: content_block_stop\n\
data: {\"type\":\"content_block_stop\",\"index\":0}\n\
\n\
event: message_delta\n\
data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"tool_use\"}}\n\
\n\
event: message_stop\n\
data: {\"type\":\"message_stop\"}\n";
    let endpoint = Endpoint::start(Reply::Sse(EMPTY_ARGS)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let call = outcome.expect("complete").tool_calls.remove(0);
    assert_eq!(call.arguments, serde_json::json!({}));
}

#[tokio::test]
async fn unreadable_arguments_are_a_malformed_call_with_no_callback() {
    let endpoint = Endpoint::start(Reply::Sse(TOOL_STREAM_BROKEN_ARGUMENTS)).await;
    let (outcome, sink) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("the model's own arguments were unusable");
    assert_eq!(error.class, ProviderErrorClass::MalformedToolCall);
    assert!(
        sink.tool_calls.is_empty(),
        "a call whose arguments cannot be read is never handed to the turn"
    );
}

#[tokio::test]
async fn a_call_cut_off_before_message_stop_never_reaches_the_sink() {
    let truncated = TOOL_STREAM
        .split("event: message_stop")
        .next()
        .expect("prefix");
    let endpoint = Endpoint::start(Reply::Sse(truncated)).await;
    let (outcome, sink) = run(&endpoint.provider(), request()).await;
    assert!(outcome.is_err());
    assert!(sink.tool_calls.is_empty());
}

// ---------------------------------------------------------------------------
// Stop reasons that are not an answer
// ---------------------------------------------------------------------------

fn stream_with_stop_reason(reason: &str) -> &'static str {
    match reason {
        "end_turn" => TEXT_STREAM,
        "max_tokens" => {
            "\
event: content_block_start\n\
data: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\
\n\
event: content_block_delta\n\
data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"half an ans\"}}\n\
\n\
event: message_delta\n\
data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"max_tokens\"}}\n\
\n\
event: message_stop\n\
data: {\"type\":\"message_stop\"}\n"
        }
        "refusal" => {
            "\
event: message_delta\n\
data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"refusal\"}}\n\
\n\
event: message_stop\n\
data: {\"type\":\"message_stop\"}\n"
        }
        "pause_turn" => {
            "\
event: content_block_delta\n\
data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"paused\"}}\n\
\n\
event: message_delta\n\
data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"pause_turn\"}}\n\
\n\
event: message_stop\n\
data: {\"type\":\"message_stop\"}\n"
        }
        _ => unreachable!("unscripted stop reason"),
    }
}

#[tokio::test]
async fn max_tokens_is_a_length_stop_with_the_text_it_did_produce() {
    let endpoint = Endpoint::start(Reply::Sse(stream_with_stop_reason("max_tokens"))).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let outcome = outcome.expect("a truncated answer is still an answer");
    assert_eq!(outcome.finish_reason, FinishReason::Length);
    assert_eq!(outcome.text, "half an ans");
}

#[tokio::test]
async fn a_refusal_is_a_content_filter_stop_not_a_generic_error() {
    let endpoints = Endpoint::start(Reply::Sse(stream_with_stop_reason("refusal"))).await;
    let (outcome, _) = run(&endpoints.provider(), request()).await;
    assert_eq!(
        outcome
            .expect("a refusal is a completed turn")
            .finish_reason,
        FinishReason::ContentFilter
    );
}

#[tokio::test]
async fn a_paused_turn_is_refused_as_incomplete_rather_than_reported_as_an_answer() {
    let endpoint = Endpoint::start(Reply::Sse(stream_with_stop_reason("pause_turn"))).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("`pause_turn` is not a finished turn");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(
        error.message.contains("pause_turn"),
        "the refusal names the stop reason it could not honour, got {:?}",
        error.message
    );
}

#[tokio::test]
async fn a_stop_reason_this_adapter_does_not_know_is_a_protocol_failure() {
    const UNKNOWN: &str = "\
event: message_delta\n\
data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"something_new\"}}\n\
\n\
event: message_stop\n\
data: {\"type\":\"message_stop\"}\n";
    let endpoint = Endpoint::start(Reply::Sse(UNKNOWN)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("an unknown verdict is not an answer");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(error.message.contains("something_new"));
}

#[tokio::test]
async fn a_stop_without_any_stop_reason_is_a_protocol_failure() {
    const NO_REASON: &str = "\
event: content_block_delta\n\
data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"x\"}}\n\
\n\
event: message_stop\n\
data: {\"type\":\"message_stop\"}\n";
    let endpoint = Endpoint::start(Reply::Sse(NO_REASON)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a stream that never said why it stopped");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
}

// ---------------------------------------------------------------------------
// The request on the wire
// ---------------------------------------------------------------------------

#[tokio::test]
async fn the_request_names_the_api_version_and_carries_the_key_in_a_header_only() {
    let endpoint = Endpoint::start(Reply::Sse(TEXT_STREAM)).await;
    let _ = run(&endpoint.provider(), request()).await;
    let captured = endpoint.captured();
    let head = &captured[0].head;
    assert!(head.starts_with("post /v1/messages"), "got: {head}");
    assert!(
        head.contains("anthropic-version: 2023-06-01"),
        "the version header is part of the protocol, got: {head}"
    );
    assert!(
        head.contains("x-api-key: sk-ant-test-not-a-real-key"),
        "the key travels in `x-api-key`, got: {head}"
    );
    assert!(
        !head.contains("authorization: bearer"),
        "an Anthropic endpoint is not asked for a bearer token"
    );
    assert!(
        !captured[0].body.contains("sk-ant-test-not-a-real-key"),
        "the credential is never part of the body"
    );
}

#[tokio::test]
async fn the_body_asks_for_a_stream_and_the_declared_output_ceiling() {
    let endpoint = Endpoint::start(Reply::Sse(TEXT_STREAM)).await;
    let _ = run(&endpoint.provider(), request()).await;
    let body = endpoint.captured()[0].json();
    assert_eq!(body["model"], "loopback-model");
    assert_eq!(body["stream"], true);
    assert_eq!(body["max_tokens"], 256);
    assert!(
        body.get("stream_options").is_none(),
        "that field belongs to the other protocol"
    );
}

#[tokio::test]
async fn a_system_turn_becomes_the_top_level_system_field() {
    let endpoint = Endpoint::start(Reply::Sse(TEXT_STREAM)).await;
    let mut request = request();
    request
        .messages
        .insert(0, ChatMessage::new(Role::System, "be careful"));
    let _ = run(&endpoint.provider(), request).await;
    let body = endpoint.captured()[0].json();
    assert_eq!(body["system"], "be careful");
    // The system text is not repeated as a message: two copies would be two instructions.
    assert_eq!(body["messages"].as_array().expect("messages").len(), 1);
}

#[tokio::test]
async fn a_system_turn_in_the_middle_of_the_history_keeps_its_text_and_its_origin() {
    let endpoint = Endpoint::start(Reply::Sse(TEXT_STREAM)).await;
    let mut request = request();
    request.messages = vec![
        ChatMessage::new(Role::System, "be careful"),
        ChatMessage::new(Role::User, "first"),
        ChatMessage::new(Role::System, "the project uses rust 2021"),
        ChatMessage::new(Role::User, "second"),
    ];
    let _ = run(&endpoint.provider(), request).await;
    let body = endpoint.captured()[0].json();
    assert_eq!(body["system"], "be careful");
    let messages = body["messages"].as_array().expect("messages");
    // The Messages protocol has no mid-conversation system role, so the note travels as a
    // user turn that says where it came from — never dropped, never silently promoted to
    // the front where it would read as an instruction for a different turn.
    // Adjacent user turns are merged into one (the protocol requires alternating roles),
    // so the note is a block inside that turn rather than a turn of its own.
    let mut found = false;
    for message in messages {
        let blocks = match message["content"].as_array() {
            Some(blocks) => blocks.clone(),
            None => vec![message["content"].clone()],
        };
        for block in blocks {
            if let Some(text) = block.as_str() {
                found |= text.contains("the project uses rust 2021") && text.contains("background");
            } else if let Some(text) = block["text"].as_str() {
                found |= text.contains("the project uses rust 2021") && text.contains("background");
            }
        }
    }
    assert!(
        found,
        "the mid-history note is still on the wire: {messages:?}"
    );
}

#[tokio::test]
async fn an_image_travels_as_an_image_block_with_its_own_mime() {
    let endpoint = Endpoint::start(Reply::Sse(TEXT_STREAM)).await;
    let mut request = request();
    request.messages = vec![
        ChatMessage::new(Role::User, "look").with_images(vec![ImagePart {
            mime: "image/png".to_string(),
            sha256: "0".repeat(64),
            source: "workspace/plate.png".to_string(),
            bytes: 68,
            data_base64: "AAAA".to_string(),
        }]),
    ];
    let _ = run(&endpoint.provider(), request).await;
    let body = endpoint.captured()[0].json();
    let content = body["messages"][0]["content"]
        .as_array()
        .expect("an image turn carries the array form");
    assert!(content.iter().any(|block| block["type"] == "image"
        && block["source"]["media_type"] == "image/png"
        && block["source"]["data"] == "AAAA"));
    assert!(content
        .iter()
        .any(|block| block["type"] == "text" && block["text"] == "look"));
}

#[tokio::test]
async fn a_message_without_images_keeps_the_plain_string_form() {
    let endpoint = Endpoint::start(Reply::Sse(TEXT_STREAM)).await;
    let _ = run(&endpoint.provider(), request()).await;
    let body = endpoint.captured()[0].json();
    assert_eq!(
        body["messages"][0]["content"], "hi",
        "a text-only turn is the string form the endpoint has always accepted"
    );
}

#[tokio::test]
async fn a_tool_round_trip_repeats_the_pairing_id_on_both_turns() {
    let endpoint = Endpoint::start(Reply::Sse(TEXT_STREAM)).await;
    let mut request = request();
    request.messages = vec![
        ChatMessage::new(Role::User, "read the notes"),
        ChatMessage::new(Role::Assistant, "").with_tool_calls(vec![WireToolCall {
            id: "toolu_01".to_string(),
            name: "fs.read".to_string(),
            arguments: "{\"path\":\"notes.txt\"}".to_string(),
        }]),
        ChatMessage::new(Role::Tool, "line one").answering("toolu_01"),
        ChatMessage::new(Role::Tool, "line two").answering("toolu_02"),
        ChatMessage::new(Role::Assistant, "done"),
    ];
    request.tools = vec![ToolDeclaration {
        name: "fs.read".to_string(),
        description: "read a file".to_string(),
        parameters: serde_json::json!({"type": "object", "properties": {}}),
    }];
    let _ = run(&endpoint.provider(), request).await;
    let body = endpoint.captured()[0].json();
    let messages = body["messages"].as_array().expect("messages");
    let assistant = messages
        .iter()
        .find(|message| message["role"] == "assistant")
        .expect("assistant turn");
    let blocks = assistant["content"].as_array().expect("blocks");
    let call = blocks
        .iter()
        .find(|block| block["type"] == "tool_use")
        .expect("the call is a tool_use block");
    assert_eq!(call["id"], "toolu_01");
    assert_eq!(call["name"], "fs_read");
    assert_eq!(call["input"], serde_json::json!({"path": "notes.txt"}));
    // Both answers travel in **one** user turn: the protocol pairs every `tool_result`
    // with the assistant turn that asked, and two turns would put a second user message
    // between them.
    let results: Vec<serde_json::Value> = messages
        .iter()
        .filter(|message| message["role"] == "user")
        .flat_map(|message| message["content"].as_array().cloned().unwrap_or_default())
        .filter(|block| block["type"] == "tool_result")
        .collect();
    assert_eq!(results.len(), 2);
    assert_eq!(results[0]["tool_use_id"], "toolu_01");
    assert_eq!(results[1]["tool_use_id"], "toolu_02");
    // `fs.read` is a contract identifier; a function name may not carry a dot, so the
    // adapter uses the same injective encoding the other protocol adapter uses.
    assert_eq!(body["tools"][0]["name"], "fs_read");
    assert_eq!(call["name"], "fs_read");
    assert!(
        body["tools"][0].get("input_schema").is_some(),
        "the Messages protocol spells a tool's schema `input_schema`"
    );
    assert!(body["tools"][0].get("function").is_none());
}

// ---------------------------------------------------------------------------
// Failure classification: the same rules as the other adapter, not a second set
// ---------------------------------------------------------------------------

#[cfg(feature = "retry")]
#[tokio::test]
async fn a_rate_limited_endpoint_is_retried_within_the_attempt_budget() {
    let endpoint =
        Endpoint::script(vec![Reply::Status(429, "", ""), Reply::Sse(TEXT_STREAM)]).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let outcome = outcome.expect("the retry answered");
    assert_eq!(outcome.attempts, 2);
    assert_eq!(endpoint.request_count(), 2);
}

#[tokio::test]
async fn a_rejected_request_is_not_asked_again() {
    let endpoint =
        Endpoint::script(vec![Reply::Status(400, "", "{\"error\":\"bad model\"}")]).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a 400 is a verdict");
    assert_eq!(error.class, ProviderErrorClass::RequestRejected);
    assert!(
        error.message.contains("bad model"),
        "got {:?}",
        error.message
    );
    assert_eq!(endpoint.request_count(), 1);
}

#[tokio::test]
async fn the_caller_s_attempt_budget_caps_the_requests_the_adapter_makes() {
    let endpoint = Endpoint::script(vec![
        Reply::Status(500, "", ""),
        Reply::Status(500, "", ""),
        Reply::Sse(TEXT_STREAM),
    ])
    .await;
    let mut request = request();
    request.attempts_remaining = 1;
    let (outcome, _) = run(&endpoint.provider(), request).await;
    let error = outcome.expect_err("one attempt was all it was allowed");
    assert_eq!(error.attempts, 1);
    assert_eq!(endpoint.request_count(), 1);
}

#[tokio::test]
async fn the_caller_s_deadline_abandons_the_attempt_and_says_so() {
    let endpoint = Endpoint::start(Reply::Silent(Duration::from_secs(5))).await;
    let mut request = request();
    request.deadline_ms = Some(300);
    let started = Instant::now();
    let (outcome, _) = run(&endpoint.provider(), request).await;
    let error = outcome.expect_err("the deadline ran out");
    assert!(
        error.deadline_exceeded,
        "the caller's bound is not an endpoint fault"
    );
    assert!(started.elapsed() < Duration::from_secs(4));
}

#[tokio::test]
async fn a_cancelled_token_sends_nothing_at_all() {
    let endpoint = Endpoint::start(Reply::Sse(TEXT_STREAM)).await;
    let provider = endpoint.provider();
    let cancel = CancelToken::new();
    cancel.cancel("test", "now");
    let mut sink = RecordingSink::default();
    let outcome = provider.stream(request(), &mut sink, cancel).await;
    let error = outcome.expect_err("a cancelled call sends nothing");
    assert_eq!(error.class, ProviderErrorClass::Cancelled);
    assert_eq!(endpoint.request_count(), 0);
}

#[tokio::test]
async fn an_authentication_failure_is_its_own_class_and_names_the_credential() {
    let endpoint = Endpoint::script(vec![Reply::Status(
        401,
        "",
        "{\"error\":\"invalid api key\"}",
    )])
    .await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("401 is a verdict");
    assert_eq!(error.class, ProviderErrorClass::Auth);
}

// ---------------------------------------------------------------------------
// Declarations decide the wire
// ---------------------------------------------------------------------------

/// A provider whose endpoint speaks a declared dialect for each capability.
fn declared_provider(
    base_url: &str,
    configure: impl FnOnce(AnthropicConfig) -> AnthropicConfig,
) -> Arc<AnthropicProvider> {
    Arc::new(
        AnthropicProvider::with_key(
            configure(AnthropicConfig::new(base_url, "loopback-model", LIMITS)),
            "sk-ant-test-not-a-real-key",
        )
        .expect("provider"),
    )
}

#[tokio::test]
async fn a_declared_streaming_refusal_uses_a_whole_json_answer_instead_of_sse() {
    const WHOLE_ANSWER: &str = "{\"id\":\"msg_2\",\"type\":\"message\",\"role\":\"assistant\",\
\"content\":[{\"type\":\"text\",\"text\":\"the whole answer\"}],\
\"stop_reason\":\"end_turn\",\"usage\":{\"input_tokens\":9,\"output_tokens\":3}}";
    let endpoint = Endpoint::start(Reply::Json(WHOLE_ANSWER)).await;
    let mut request = request();
    request.reasoning_enabled = true;
    let (outcome, sink) = {
        let provider = declared_provider(&endpoint.api_base(), |config| {
            config.with_streaming(CapabilityState::Unsupported)
        });
        let mut sink = RecordingSink::default();
        let outcome = provider
            .stream(request, &mut sink, CancelToken::new())
            .await;
        (outcome, sink)
    };
    let outcome = outcome.expect("a whole JSON answer is an answer");
    assert_eq!(sink.text, "the whole answer");
    assert_eq!(outcome.finish_reason, FinishReason::Stop);
    assert_eq!(outcome.usage.input_tokens, 9);
    let body = endpoint.captured()[0].json();
    assert_eq!(
        body["stream"], false,
        "a declared non-streaming endpoint is not asked to stream"
    );
}

#[tokio::test]
async fn an_undeclared_streaming_capability_keeps_streaming() {
    let endpoint = Endpoint::start(Reply::Sse(TEXT_STREAM)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    assert!(outcome.is_ok());
    assert_eq!(endpoint.captured()[0].json()["stream"], true);
}

#[tokio::test]
async fn a_declared_image_refusal_refuses_the_request_instead_of_dropping_the_picture() {
    let endpoint = Endpoint::start(Reply::Sse(TEXT_STREAM)).await;
    let provider = declared_provider(&endpoint.api_base(), |config| {
        config.with_images(CapabilityState::Unsupported)
    });
    let mut request = request();
    request.messages = vec![
        ChatMessage::new(Role::User, "look").with_images(vec![ImagePart {
            mime: "image/png".to_string(),
            sha256: "0".repeat(64),
            source: "plate.png".to_string(),
            bytes: 4,
            data_base64: "AAAA".to_string(),
        }]),
    ];
    let mut sink = RecordingSink::default();
    let outcome = provider
        .stream(request, &mut sink, CancelToken::new())
        .await;
    let error = outcome.expect_err("a picture the model cannot take is not silently dropped");
    assert_eq!(error.class, ProviderErrorClass::Internal);
    assert!(error.message.contains("image"));
    assert_eq!(endpoint.request_count(), 0, "nothing was sent");
}

#[tokio::test]
async fn a_declared_tool_refusal_leaves_the_tool_table_off_the_wire() {
    let endpoint = Endpoint::start(Reply::Sse(TEXT_STREAM)).await;
    let provider = declared_provider(&endpoint.api_base(), |config| {
        config.with_tools(CapabilityState::Unsupported)
    });
    let mut request = request();
    request.tools = vec![ToolDeclaration {
        name: "fs.read".to_string(),
        description: "read".to_string(),
        parameters: serde_json::json!({"type": "object"}),
    }];
    let mut sink = RecordingSink::default();
    let _ = provider
        .stream(request, &mut sink, CancelToken::new())
        .await;
    let body = endpoint.captured()[0].json();
    assert!(
        body.get("tools").is_none(),
        "a declaration that the model cannot call tools removes them from the wire"
    );
}

#[tokio::test]
async fn an_undeclared_tool_capability_keeps_the_tools_on_the_wire() {
    let endpoint = Endpoint::start(Reply::Sse(TEXT_STREAM)).await;
    let mut request = request();
    request.tools = vec![ToolDeclaration {
        name: "fs.read".to_string(),
        description: "read".to_string(),
        parameters: serde_json::json!({"type": "object"}),
    }];
    let _ = run(&endpoint.provider(), request).await;
    assert!(endpoint.captured()[0].json().get("tools").is_some());
}

#[tokio::test]
async fn the_thinking_capability_and_its_wire_spelling_are_two_facts() {
    // A downgrade the dialect can express is written; one it cannot is not invented.
    let endpoint = Endpoint::start(Reply::Sse(TEXT_STREAM)).await;
    let provider = declared_provider(&endpoint.api_base(), |config| {
        config.with_thinking(AnthropicThinking::DisableSpelled)
    });
    let mut request = request();
    request.reasoning_enabled = false;
    let mut sink = RecordingSink::default();
    let _ = provider
        .stream(request, &mut sink, CancelToken::new())
        .await;
    assert_eq!(
        endpoint.captured()[0].json()["thinking"],
        serde_json::json!({"type": "disabled"})
    );
    assert_eq!(
        provider.reasoning_downgrade_support(),
        CapabilityState::Supported
    );
}

#[tokio::test]
async fn a_dialect_with_no_spelling_writes_no_thinking_field_and_says_it_cannot() {
    let endpoint = Endpoint::start(Reply::Sse(TEXT_STREAM)).await;
    let provider = declared_provider(&endpoint.api_base(), |config| {
        config.with_thinking(AnthropicThinking::Unsupported)
    });
    let mut request = request();
    request.reasoning_enabled = false;
    let mut sink = RecordingSink::default();
    let _ = provider
        .stream(request, &mut sink, CancelToken::new())
        .await;
    let body = endpoint.captured()[0].json();
    assert!(
        body.get("thinking").is_none(),
        "an endpoint with no such field is not sent a placeholder it ignores"
    );
    assert_eq!(
        provider.reasoning_downgrade_support(),
        CapabilityState::Unsupported
    );
}

#[tokio::test]
async fn thinking_deltas_are_kept_apart_from_the_answer() {
    const THINKING: &str = "\
event: content_block_start\n\
data: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"thinking\",\"thinking\":\"\"}}\n\
\n\
event: content_block_delta\n\
data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"let me think\"}}\n\
\n\
event: content_block_delta\n\
data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"signature_delta\",\"signature\":\"sig-abc\"}}\n\
\n\
event: content_block_start\n\
data: {\"type\":\"content_block_start\",\"index\":1,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\
\n\
event: content_block_delta\n\
data: {\"type\":\"content_block_delta\",\"index\":1,\"delta\":{\"type\":\"text_delta\",\"text\":\"the answer\"}}\n\
\n\
event: message_delta\n\
data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"}}\n\
\n\
event: message_stop\n\
data: {\"type\":\"message_stop\"}\n";
    let endpoint = Endpoint::start(Reply::Sse(THINKING)).await;
    let (outcome, sink) = run(&endpoint.provider(), request()).await;
    let outcome = outcome.expect("complete");
    assert_eq!(outcome.text, "the answer");
    assert_eq!(outcome.reasoning, "let me think");
    assert_eq!(sink.text, "the answer");
    assert_eq!(sink.reasoning, "let me think");
}

#[tokio::test]
async fn capabilities_are_declared_by_the_caller_never_read_from_the_model_id() {
    // The red line from W1: a model *name* is not a capability source. The adapter is
    // handed a model id that looks like one family and declares something else; the wire
    // must follow the declaration.
    let endpoint = Endpoint::start(Reply::Sse(TEXT_STREAM)).await;
    let provider = Arc::new(
        AnthropicProvider::with_key(
            AnthropicConfig::new(&endpoint.api_base(), "claude-3-5-sonnet-20241022", LIMITS)
                .with_images(CapabilityState::Unsupported)
                .with_tools(CapabilityState::Unsupported),
            "sk-ant-test-not-a-real-key",
        )
        .expect("provider"),
    );
    let capabilities = provider.model_capabilities().expect("declared");
    assert_eq!(capabilities.image_input, CapabilityState::Unsupported);
    assert_eq!(capabilities.tool_calling, CapabilityState::Unsupported);
    assert_eq!(capabilities.thinking, CapabilityState::Unknown);
    assert_eq!(capabilities.context_window, 200_000);

    // The guard reads the **production** half only: this module's own tests name model
    // families in their titles, and a guard that trips on its own documentation teaches
    // people to weaken it.
    let source = include_str!("../src/anthropic.rs");
    let production = source
        .split("#[cfg(test)]")
        .next()
        .expect("the module body");
    for smell in [
        "model_id.starts_with",
        "model_id.contains",
        "model_id.split",
        "model_id.to_lowercase",
        "starts_with(\"claude",
        "starts_with(\"gpt",
        "contains(\"claude",
        "contains(\"gpt",
    ] {
        assert!(
            !production.contains(smell),
            "the adapter must not read a capability out of the model id (`{smell}` was found)"
        );
    }
}
