//! The OpenAI Responses adapter, at the provider boundary.
//!
//! Everything here runs against a real `127.0.0.1` fixture: a real socket, a real HTTP
//! request, a real SSE body. No credential, no outside network, nothing in this file can
//! reach a real endpoint.
//!
//! Four facts the Responses protocol states **differently from the other three**, and which
//! are therefore the shapes this file is built around:
//!
//! * the stream has **no terminator payload**: `response.completed` /
//!   `response.incomplete` / `response.failed` are the three ways it can end, and a body that
//!   ends without one is a transport failure;
//! * a function call is a **top-level item** paired by `call_id`, so the answering
//!   `function_call_output` repeats that id and nothing is paired by name;
//! * `output_tokens` **already contains** `output_tokens_details.reasoning_tokens`, so the
//!   generated side is not summed — the opposite of GenerateContent;
//! * a function tool is **flat** (`{type, name, description, parameters}`), and the answer
//!   ceiling is spelled `max_output_tokens`.
//!
//! The bounds, the retry classes, the framing, the tool-name encoding and the redaction are
//! the *shared* ones ([`pet_providers::sse`], [`pet_providers::transport`],
//! [`pet_providers::retry`]); these tests re-assert them here because a fourth adapter is
//! exactly where a second copy of a rule would go unnoticed.

// The retry-gated tests are the only users of a few helpers in an ablated build, so
// the dead-code lint is turned off exactly there: silencing it unconditionally would
// also hide a helper the default build stopped using.
#![cfg_attr(not(feature = "retry"), allow(dead_code))]

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use pet_kernel::cancel::CancelToken;
use pet_kernel::ports::{
    CapabilityState, ChatMessage, FinishReason, ImagePart, ModelLimits, Provider, ProviderError,
    ProviderErrorClass, ProviderErrorStage, ProviderRequest, RecordingSink, Role, ToolDeclaration,
    UsageSource, WireToolCall,
};
use pet_providers::responses::{ResponsesConfig, ResponsesProvider, ResponsesThinking};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

// ---------------------------------------------------------------------------
// A real loopback endpoint
// ---------------------------------------------------------------------------

#[derive(Clone, Debug)]
struct Captured {
    head: String,
    /// The request target as it appeared on the request line, e.g. `/v1/responses`.
    target: String,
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
    Sse(String),
    /// A `200` with `content-type: application/json` (the non-streaming path).
    Json(String),
    /// A status line plus a body.
    Status(u16, String),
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
                Reply::Status(500, String::new())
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
                            respond(stream, "200 OK", "text/event-stream", &body).await
                        }
                        Reply::Json(body) => {
                            respond(stream, "200 OK", "application/json", &body).await
                        }
                        Reply::Status(status, body) => {
                            let head = match status {
                                429 => "429 Too Many Requests\r\nRetry-After: 1",
                                400 => "400 Bad Request",
                                401 => "401 Unauthorized",
                                500 => "500 Internal Server Error",
                                _ => "500 Internal Server Error",
                            };
                            respond(stream, head, "application/json", &body).await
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

    /// The versioned API root this adapter expects (`{base}/v1`).
    fn api_base(&self) -> String {
        format!("{}/v1", self.base_url)
    }

    fn provider(&self) -> Arc<ResponsesProvider> {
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
    let target = head
        .lines()
        .next()
        .and_then(|line| line.split_whitespace().nth(1))
        .unwrap_or_default()
        .to_string();
    Some((
        stream,
        Captured {
            head: head.to_ascii_lowercase(),
            target,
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
    context_window: 400_000,
    max_output_tokens: 8_192,
};

const MODEL: &str = "responses-loopback";

fn provider_for(base_url: &str) -> ResponsesProvider {
    ResponsesProvider::with_key(
        ResponsesConfig::new(base_url, MODEL, LIMITS),
        "not-a-real-key",
    )
    .expect("provider")
}

fn request() -> ProviderRequest {
    ProviderRequest {
        request_id: "request:r1".to_string(),
        provider_id: format!("openai-responses:{MODEL}"),
        model_id: MODEL.to_string(),
        messages: vec![ChatMessage::new(Role::User, "hi")],
        tools: vec![],
        max_tokens: 256,
        reasoning_enabled: true,
        attempts_remaining: u32::MAX,
        deadline_ms: None,
    }
}

async fn run(
    provider: &Arc<ResponsesProvider>,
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

/// One SSE frame: the event name, and its payload. The name is what a real endpoint sends
/// beside the payload's own `type`; the framer ignores it and the payload decides.
fn event(kind: &str, payload: &str) -> String {
    format!("event: {kind}\ndata: {payload}\n\n")
}

/// A text answer spread over two deltas, then `response.completed` with the usage.
fn text_stream() -> String {
    [
        event(
            "response.created",
            r#"{"type":"response.created","response":{"id":"resp_1","status":"in_progress","output":[]}}"#,
        ),
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"message","id":"msg_1","role":"assistant","content":[]}}"#,
        ),
        event(
            "response.output_text.delta",
            r#"{"type":"response.output_text.delta","item_id":"msg_1","output_index":0,"content_index":0,"delta":"the answer "}"#,
        ),
        event(
            "response.output_text.delta",
            r#"{"type":"response.output_text.delta","item_id":"msg_1","output_index":0,"content_index":0,"delta":"is 4711"}"#,
        ),
        event(
            "response.output_text.done",
            r#"{"type":"response.output_text.done","item_id":"msg_1","output_index":0,"content_index":0,"text":"the answer is 4711"}"#,
        ),
        event(
            "response.output_item.done",
            r#"{"type":"response.output_item.done","output_index":0,"item":{"type":"message","id":"msg_1","role":"assistant","content":[{"type":"output_text","text":"the answer is 4711"}]}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"resp_1","status":"completed","output":[{"type":"message","id":"msg_1","role":"assistant","content":[{"type":"output_text","text":"the answer is 4711"}]}],"usage":{"input_tokens":11,"input_tokens_details":{"cached_tokens":0},"output_tokens":4,"output_tokens_details":{"reasoning_tokens":0},"total_tokens":15}}}"#,
        ),
    ]
    .concat()
}

/// The usage fold this protocol needs: the cache is a **subset** of the input, and the
/// reasoning tokens are a **subset** of the output.
fn usage_stream() -> String {
    [
        event(
            "response.output_text.delta",
            r#"{"type":"response.output_text.delta","output_index":0,"delta":"ok"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"resp_2","status":"completed","output":[{"type":"message","id":"msg_2","role":"assistant","content":[{"type":"output_text","text":"ok"}]}],"usage":{"input_tokens":120,"input_tokens_details":{"cached_tokens":100},"output_tokens":25,"output_tokens_details":{"reasoning_tokens":5},"total_tokens":145}}}"#,
        ),
    ]
    .concat()
}

/// A function call: announced as its own item, arguments streamed as text, then the complete
/// string, then the terminal event that repeats the finished item.
fn function_call_stream() -> String {
    [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","id":"fc_1","call_id":"operation:1-1","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.function_call_arguments.delta",
            r#"{"type":"response.function_call_arguments.delta","item_id":"fc_1","output_index":0,"delta":"{\"path\":"}"#,
        ),
        event(
            "response.function_call_arguments.delta",
            r#"{"type":"response.function_call_arguments.delta","item_id":"fc_1","output_index":0,"delta":"\"notes.txt\"}"}"#,
        ),
        event(
            "response.function_call_arguments.done",
            r#"{"type":"response.function_call_arguments.done","item_id":"fc_1","output_index":0,"arguments":"{\"path\":\"notes.txt\"}"}"#,
        ),
        event(
            "response.output_item.done",
            r#"{"type":"response.output_item.done","output_index":0,"item":{"type":"function_call","id":"fc_1","call_id":"operation:1-1","name":"fs_read","arguments":"{\"path\":\"notes.txt\"}"}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"resp_3","status":"completed","output":[{"type":"function_call","id":"fc_1","call_id":"operation:1-1","name":"fs_read","arguments":"{\"path\":\"notes.txt\"}"}],"usage":{"input_tokens":30,"output_tokens":9,"total_tokens":39}}}"#,
        ),
    ]
    .concat()
}

fn tool_declaration() -> ToolDeclaration {
    ToolDeclaration {
        name: "fs.read".to_string(),
        description: "read a file".to_string(),
        parameters: serde_json::json!({
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        }),
    }
}

fn body_for(provider: &ResponsesProvider, request: &ProviderRequest) -> serde_json::Value {
    pet_providers::responses::request_body_for_test(provider, request).expect("the request encodes")
}

// ---------------------------------------------------------------------------
// Decoding: text, usage, and the terminal event
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_text_stream_completes_with_its_usage_and_its_status() {
    let endpoint = Endpoint::start(Reply::Sse(text_stream())).await;
    let (outcome, sink) = run(&endpoint.provider(), request()).await;
    let outcome = outcome.expect("the answer completes");
    assert_eq!(outcome.finish_reason, FinishReason::Stop);
    assert_eq!(
        outcome.text, "the answer is 4711",
        "the deltas are joined once"
    );
    assert_eq!(outcome.usage.input_tokens, 11);
    assert_eq!(outcome.usage.output_tokens, 4);
    assert_eq!(outcome.usage.source, UsageSource::ProviderStreamFinal);
    assert_eq!(outcome.attempts, 1);
    assert_eq!(sink.text, "the answer is 4711");
    // The request went where this protocol puts it, with the key in a header.
    let captured = endpoint.captured();
    assert_eq!(captured.len(), 1);
    assert_eq!(captured[0].target, "/v1/responses");
    assert!(
        captured[0]
            .head
            .contains("authorization: bearer not-a-real-key"),
        "the key travels in a header: {}",
        captured[0].head
    );
    assert_eq!(captured[0].json()["stream"], true);
}

#[tokio::test]
async fn the_reasoning_tokens_are_a_subset_of_the_output_and_the_cache_a_subset_of_the_input() {
    // The opposite of GenerateContent: `output_tokens` already contains the reasoning
    // tokens and the endpoint's own `total_tokens` is input + output. Summing here would
    // charge the answer twice; summing the cache into the input would claim a prompt 100
    // tokens longer than the one that was sent.
    let endpoint = Endpoint::start(Reply::Sse(usage_stream())).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let usage = outcome.expect("the answer completes").usage;
    assert_eq!(usage.input_tokens, 120, "the whole prompt, not 120 + 100");
    assert_eq!(usage.cached_input_tokens, Some(100));
    assert_eq!(usage.output_tokens, 25, "25 generated, 5 of which reasoned");
    assert_eq!(usage.reasoning_tokens, Some(5));
    assert_eq!(
        usage.total(),
        145,
        "which is what the endpoint called total"
    );
}

#[tokio::test]
async fn a_body_that_ends_without_a_terminal_event_is_a_transport_failure() {
    // No `[DONE]`, no status: the body simply stopped. Nothing from it can prove its items
    // were complete, so nothing from it is used and no tool call is dispatched.
    let truncated = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","id":"fc_1","call_id":"operation:1-1","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.function_call_arguments.delta",
            r#"{"type":"response.function_call_arguments.delta","output_index":0,"delta":"{\"path\":\"a\"}"}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(truncated)).await;
    let (outcome, sink) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a body that stops mid-stream is not an answer");
    assert_eq!(error.class, ProviderErrorClass::Transport);
    assert_eq!(error.stage, Some(ProviderErrorStage::Stream));
    assert!(
        error.message.contains("response.completed"),
        "the refusal names what never arrived: {error:?}"
    );
    assert!(
        sink.tool_calls.is_empty(),
        "no half-paired call is dispatched"
    );
}

#[tokio::test]
async fn a_failed_response_is_a_protocol_failure_that_names_the_endpoint_s_code() {
    let failed = event(
        "response.failed",
        r#"{"type":"response.failed","response":{"id":"resp_4","status":"failed","error":{"code":"server_error","message":"the model fell over"},"output":[]}}"#,
    );
    let endpoint = Endpoint::start(Reply::Sse(failed)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a failed response is not an answer");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(error.message.contains("server_error"), "{error:?}");
    assert!(error.message.contains("the model fell over"), "{error:?}");
}

#[tokio::test]
async fn an_error_event_inside_a_200_is_a_refusal_that_sticks() {
    let body = [
        event(
            "response.output_text.delta",
            r#"{"type":"response.output_text.delta","output_index":0,"delta":"half an ans"}"#,
        ),
        event(
            "error",
            r#"{"type":"error","code":"rate_limit_exceeded","message":"slow down","param":null}"#,
        ),
        // Even a terminal event after the error does not rescue the turn: the stream already
        // said it failed, and a half-answer that looks complete is the failure mode this
        // sticky state exists for.
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"resp_5","status":"completed","output":[],"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("an error inside a 200 is still an error");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(error.message.contains("rate_limit_exceeded"), "{error:?}");
}

#[tokio::test]
async fn an_event_this_adapter_does_not_know_is_named_rather_than_skipped() {
    // An event type nobody taught this adapter could carry answer content; ignoring it would
    // report an answer shorter than the one the model produced.
    let body = [
        event(
            "response.output_text.delta",
            r#"{"type":"response.output_text.delta","output_index":0,"delta":"ok"}"#,
        ),
        event(
            "response.something_new.delta",
            r#"{"type":"response.something_new.delta","delta":"more"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("an unknown event is a refusal");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(
        error.message.contains("response.something_new.delta"),
        "the refusal names the event: {error:?}"
    );
}

#[tokio::test]
async fn an_incomplete_response_over_its_token_ceiling_is_a_truncation_not_a_failure() {
    let body = [
        event(
            "response.output_text.delta",
            r#"{"type":"response.output_text.delta","output_index":0,"delta":"partial"}"#,
        ),
        event(
            "response.incomplete",
            r#"{"type":"response.incomplete","response":{"id":"resp_6","status":"incomplete","incomplete_details":{"reason":"max_output_tokens"},"output":[{"type":"message","id":"m","role":"assistant","content":[{"type":"output_text","text":"partial"}]}],"usage":{"input_tokens":10,"output_tokens":3,"total_tokens":13}}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let outcome = outcome.expect("a declared truncation is not a failure");
    assert_eq!(outcome.finish_reason, FinishReason::Length);
    assert_eq!(outcome.text, "partial");
}

#[tokio::test]
async fn an_incomplete_reason_this_adapter_does_not_know_is_a_protocol_refusal() {
    let body = event(
        "response.incomplete",
        r#"{"type":"response.incomplete","response":{"id":"r","status":"incomplete","incomplete_details":{"reason":"something_new"},"output":[]}}"#,
    );
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("an unknown incomplete reason is not a truncation we can name");
    assert!(error.message.contains("something_new"), "{error:?}");
}

#[tokio::test]
async fn a_refusal_is_the_model_s_answer_and_the_turn_says_the_model_declined() {
    let body = [
        event(
            "response.refusal.delta",
            r#"{"type":"response.refusal.delta","output_index":0,"delta":"I can't help with that."}"#,
        ),
        event(
            "response.output_item.done",
            r#"{"type":"response.output_item.done","output_index":0,"item":{"type":"message","id":"m","role":"assistant","content":[{"type":"refusal","refusal":"I can't help with that."}]}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[{"type":"message","id":"m","role":"assistant","content":[{"type":"refusal","refusal":"I can't help with that."}]}],"usage":{"input_tokens":5,"output_tokens":7,"total_tokens":12}}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let outcome = outcome.expect("a refusal is a completed response");
    assert_eq!(outcome.finish_reason, FinishReason::ContentFilter);
    assert_eq!(outcome.text, "I can't help with that.");
}

#[tokio::test]
async fn an_output_item_this_adapter_does_not_know_is_named() {
    let body = event(
        "response.output_item.added",
        r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"web_search_call","id":"ws_1","status":"in_progress"}}"#,
    );
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("an item we cannot represent is a refusal");
    assert!(error.message.contains("web_search_call"), "{error:?}");
}

// ---------------------------------------------------------------------------
// Decoding: the tool call and its pairing
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_function_call_becomes_one_draft_paired_by_call_id() {
    let endpoint = Endpoint::start(Reply::Sse(function_call_stream())).await;
    let mut ask = request();
    ask.tools = vec![tool_declaration()];
    let (outcome, sink) = run(&endpoint.provider(), ask).await;
    let outcome = outcome.expect("the call completes");
    assert_eq!(outcome.finish_reason, FinishReason::ToolUse);
    assert_eq!(
        outcome.tool_calls.len(),
        1,
        "announced once, dispatched once"
    );
    let draft = &outcome.tool_calls[0];
    assert_eq!(draft.tool_name, "fs.read", "the wire name maps back");
    assert_eq!(draft.arguments, serde_json::json!({"path": "notes.txt"}));
    assert_eq!(sink.tool_calls.len(), 1);
    // The tool declaration went out in this protocol's flat shape.
    let body = endpoint.captured()[0].json();
    assert_eq!(body["tools"][0]["type"], "function");
    assert_eq!(body["tools"][0]["name"], "fs_read");
    assert!(
        body["tools"][0].get("function").is_none(),
        "the nested Chat Completions shape is refused by this endpoint: {body}"
    );
}

#[tokio::test]
async fn a_model_invented_tool_name_is_dispatched_as_undeclared_not_guessed() {
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","id":"fc","call_id":"operation:1-9","name":"fs_teleport","arguments":"{}"}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[{"type":"function_call","id":"fc","call_id":"operation:1-9","name":"fs_teleport","arguments":"{}"}]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let outcome = outcome.expect("the response completes");
    assert_eq!(outcome.tool_calls.len(), 1);
    assert!(
        outcome.tool_calls[0].tool_name.starts_with("undeclared."),
        "an unknown name is named, not mapped: {:?}",
        outcome.tool_calls[0].tool_name
    );
}

#[tokio::test]
async fn arguments_that_are_not_a_json_object_are_a_malformed_call_with_zero_dispatch() {
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","id":"fc","call_id":"operation:1-3","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.function_call_arguments.done",
            r#"{"type":"response.function_call_arguments.done","output_index":0,"arguments":"[not, an, object]"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, sink) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("an unreadable call is not dispatched");
    assert_eq!(
        error.class,
        ProviderErrorClass::MalformedToolCall,
        "the model's own output was unusable, which the turn may retry once: {error:?}"
    );
    assert!(sink.tool_calls.is_empty());
}

#[tokio::test]
async fn a_half_typed_call_under_a_declared_truncation_is_pruned_and_said_so() {
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","id":"fc","call_id":"operation:1-4","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.function_call_arguments.delta",
            r#"{"type":"response.function_call_arguments.delta","output_index":0,"delta":"{\"path\":"}"#,
        ),
        event(
            "response.incomplete",
            r#"{"type":"response.incomplete","response":{"id":"r","status":"incomplete","incomplete_details":{"reason":"max_output_tokens"},"output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, sink) = run(&endpoint.provider(), request()).await;
    let outcome = outcome.expect("a declared truncation is not a protocol failure");
    assert_eq!(outcome.finish_reason, FinishReason::Length);
    assert!(
        outcome.tool_calls.is_empty(),
        "a call whose arguments were cut off is not dispatched"
    );
    assert!(sink.tool_calls.is_empty());
}

#[tokio::test]
async fn one_call_stated_twice_is_dispatched_once_even_when_the_array_positions_differ() {
    // The endpoint says the same call three times: `output_item.added`, `output_item.done`,
    // and again in the terminal event's `output` array — where positions need not match the
    // `output_index` the stream used (here the call streamed at index 1 and the terminal
    // array puts it at position 0, because the message item is absent from that array).
    // Keying calls by position would record it twice, and the loop would run the tool twice.
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":1,"item":{"type":"function_call","id":"fc","call_id":"operation:1-7","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.function_call_arguments.done",
            r#"{"type":"response.function_call_arguments.done","output_index":1,"arguments":"{\"path\":\"a.txt\"}"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[{"type":"function_call","id":"fc","call_id":"operation:1-7","name":"fs_read","arguments":"{\"path\":\"a.txt\"}"}],"usage":{"input_tokens":3,"output_tokens":4,"total_tokens":7}}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let mut ask = request();
    ask.tools = vec![tool_declaration()];
    let (outcome, sink) = run(&endpoint.provider(), ask).await;
    let outcome = outcome.expect("the response completes");
    assert_eq!(
        outcome.tool_calls.len(),
        1,
        "one call_id is one call, however many times the endpoint states it: {:?}",
        outcome.tool_calls
    );
    assert_eq!(sink.tool_calls.len(), 1, "and it reaches the sink once");
    assert_eq!(outcome.tool_calls[0].tool_name, "fs.read");
    assert_eq!(
        outcome.tool_calls[0].arguments,
        serde_json::json!({"path": "a.txt"})
    );
}

// ---------------------------------------------------------------------------
// The second round: the pair goes back on the wire
// ---------------------------------------------------------------------------

#[tokio::test]
async fn the_answer_that_comes_back_carries_both_halves_of_the_pair() {
    // The pairing this protocol needs: the assistant's `function_call` item and the tool's
    // `function_call_output` item, both naming the same `call_id`. A reply that only sent the
    // output would be refused by the endpoint.
    let endpoint = Endpoint::start(Reply::Sse(text_stream())).await;
    let mut ask = request();
    ask.tools = vec![tool_declaration()];
    ask.messages = vec![
        ChatMessage::new(Role::User, "read notes.txt"),
        ChatMessage::new(Role::Assistant, "").with_tool_calls(vec![WireToolCall {
            id: "operation:1-1".to_string(),
            name: "fs.read".to_string(),
            arguments: r#"{"path":"notes.txt"}"#.to_string(),
        }]),
        ChatMessage::new(Role::Tool, "line one").answering("operation:1-1"),
        ChatMessage::new(Role::User, "summarize"),
    ];
    let (outcome, _) = run(&endpoint.provider(), ask).await;
    outcome.expect("the second round completes");

    let body = endpoint.captured()[0].json();
    let items = body["input"].as_array().expect("input");
    let call = items
        .iter()
        .find(|item| item["type"] == "function_call")
        .expect("the call is replayed");
    let output = items
        .iter()
        .find(|item| item["type"] == "function_call_output")
        .expect("the output is replayed");
    assert_eq!(call["call_id"], "operation:1-1");
    assert_eq!(output["call_id"], "operation:1-1");
    assert_eq!(call["name"], "fs_read");
    assert_eq!(output["output"], "line one");
    // Order matters: the output answers a call that is already in the conversation.
    let call_at = items
        .iter()
        .position(|item| item["type"] == "function_call")
        .expect("position");
    let output_at = items
        .iter()
        .position(|item| item["type"] == "function_call_output")
        .expect("position");
    assert!(call_at < output_at, "the call precedes its answer");
}

// ---------------------------------------------------------------------------
// The declared non-streaming path
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_declared_non_streaming_endpoint_gets_stream_false_and_one_json_answer() {
    let whole = serde_json::json!({
        "id": "resp_7",
        "status": "completed",
        "output": [
            {"type": "message", "id": "m", "role": "assistant",
             "content": [{"type": "output_text", "text": "the whole answer"}]}
        ],
        "usage": {"input_tokens": 9, "input_tokens_details": {"cached_tokens": 4},
                  "output_tokens": 3, "output_tokens_details": {"reasoning_tokens": 1},
                  "total_tokens": 12}
    })
    .to_string();
    let endpoint = Endpoint::start(Reply::Json(whole)).await;
    let provider = Arc::new(
        ResponsesProvider::with_key(
            ResponsesConfig::new(&endpoint.api_base(), MODEL, LIMITS)
                .with_streaming(CapabilityState::Unsupported),
            "not-a-real-key",
        )
        .expect("provider"),
    );
    let (outcome, sink) = run(&provider, request()).await;
    let outcome = outcome.expect("a whole JSON answer is an answer");
    assert_eq!(outcome.finish_reason, FinishReason::Stop);
    assert_eq!(outcome.text, "the whole answer");
    assert_eq!(outcome.usage.source, UsageSource::ProviderReported);
    assert_eq!(outcome.usage.input_tokens, 9);
    assert_eq!(outcome.usage.cached_input_tokens, Some(4));
    assert_eq!(
        outcome.usage.output_tokens, 3,
        "reasoning is inside the output"
    );
    assert_eq!(sink.text, "the whole answer");
    let body = endpoint.captured()[0].json();
    assert_eq!(body["stream"], false);
}

#[tokio::test]
async fn a_whole_answer_that_is_not_json_is_a_protocol_failure() {
    let endpoint = Endpoint::start(Reply::Json("<html>not json</html>".to_string())).await;
    let provider = Arc::new(
        ResponsesProvider::with_key(
            ResponsesConfig::new(&endpoint.api_base(), MODEL, LIMITS)
                .with_streaming(CapabilityState::Unsupported),
            "not-a-real-key",
        )
        .expect("provider"),
    );
    let (outcome, _) = run(&provider, request()).await;
    let error = outcome.expect_err("an unreadable body is not an answer");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
}

// ---------------------------------------------------------------------------
// The capability narrowings, each with its own consumer
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_declared_unable_to_take_images_is_refused_before_a_request_is_sent() {
    let endpoint = Endpoint::start(Reply::Sse(text_stream())).await;
    let provider = Arc::new(
        ResponsesProvider::with_key(
            ResponsesConfig::new(&endpoint.api_base(), MODEL, LIMITS)
                .with_images(CapabilityState::Unsupported),
            "not-a-real-key",
        )
        .expect("provider"),
    );
    let mut ask = request();
    ask.messages = vec![
        ChatMessage::new(Role::User, "look").with_images(vec![ImagePart {
            mime: "image/png".to_string(),
            sha256: "0".repeat(64),
            source: "workspace/plate.png".to_string(),
            bytes: 68,
            data_base64: "iVBORw0KGgo=".to_string(),
        }]),
    ];
    let (outcome, _) = run(&provider, ask).await;
    let error = outcome.expect_err("a picture is not sent to a model declared unable to take one");
    assert_eq!(error.class, ProviderErrorClass::Internal);
    assert_eq!(
        endpoint.request_count(),
        0,
        "the refusal happens before the wire"
    );
}

#[tokio::test]
async fn a_declared_unable_to_call_tools_sends_no_tools() {
    let endpoint = Endpoint::start(Reply::Sse(text_stream())).await;
    let provider = Arc::new(
        ResponsesProvider::with_key(
            ResponsesConfig::new(&endpoint.api_base(), MODEL, LIMITS)
                .with_tools(CapabilityState::Unsupported),
            "not-a-real-key",
        )
        .expect("provider"),
    );
    let mut ask = request();
    ask.tools = vec![tool_declaration()];
    run(&provider, ask).await.0.expect("the answer completes");
    assert!(
        endpoint.captured()[0].json().get("tools").is_none(),
        "the declaration decides, not the presence of a tool table"
    );
}

#[tokio::test]
async fn an_undeclared_capability_changes_nothing_on_the_wire() {
    // What the other adapters do too: nothing declared is not "unsupported". Tools and
    // pictures still travel, and the answer is still streamed.
    let endpoint = Endpoint::start(Reply::Sse(text_stream())).await;
    let provider = endpoint.provider();
    let mut ask = request();
    ask.tools = vec![tool_declaration()];
    ask.messages = vec![
        ChatMessage::new(Role::User, "look").with_images(vec![ImagePart {
            mime: "image/png".to_string(),
            sha256: "0".repeat(64),
            source: "workspace/plate.png".to_string(),
            bytes: 68,
            data_base64: "iVBORw0KGgo=".to_string(),
        }]),
    ];
    run(&provider, ask).await.0.expect("the answer completes");
    let body = endpoint.captured()[0].json();
    assert!(body.get("tools").is_some());
    assert_eq!(
        body["input"][0]["content"][1]["type"], "input_image",
        "the image travels as a real image part: {body}"
    );
    assert_eq!(body["stream"], true);
}

// ---------------------------------------------------------------------------
// The shared rules, re-asserted for the fourth adapter
// ---------------------------------------------------------------------------

#[tokio::test]
async fn an_http_verdict_names_the_status_stage_and_never_the_key() {
    let endpoint = Endpoint::start(Reply::Status(
        401,
        r#"{"error":{"message":"bad key not-a-real-key","type":"invalid_request_error"}}"#
            .to_string(),
    ))
    .await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a 401 is not an answer");
    assert_eq!(error.class, ProviderErrorClass::Auth);
    assert_eq!(error.stage, Some(ProviderErrorStage::Header));
    assert!(
        !error.message.contains("not-a-real-key"),
        "the key echoed by the endpoint is redacted: {error:?}"
    );
}

#[tokio::test]
async fn a_cancelled_call_never_reaches_the_wire() {
    let endpoint = Endpoint::start(Reply::Sse(text_stream())).await;
    let provider = endpoint.provider();
    let cancel = CancelToken::new();
    cancel.cancel("test", "responses_wire");
    let mut sink = RecordingSink::default();
    let outcome = provider.stream(request(), &mut sink, cancel).await;
    let error = outcome.expect_err("a cancelled call is not sent");
    assert_eq!(error.class, ProviderErrorClass::Cancelled);
    assert_eq!(endpoint.request_count(), 0);
}

#[tokio::test]
async fn a_stream_past_its_total_bound_is_refused_by_the_shared_line_buffer() {
    let mut body = String::new();
    for index in 0..4_000 {
        body.push_str(&event(
            "response.output_text.delta",
            &format!(
                r#"{{"type":"response.output_text.delta","output_index":0,"delta":"piece {index} "}}"#
            ),
        ));
    }
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let provider = Arc::new(
        ResponsesProvider::with_key(
            {
                let mut config = ResponsesConfig::new(&endpoint.api_base(), MODEL, LIMITS);
                config.max_stream_bytes = 512;
                config
            },
            "not-a-real-key",
        )
        .expect("provider"),
    );
    let (outcome, sink) = run(&provider, request()).await;
    let error = outcome.expect_err("a stream past its bound is refused");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    let message = error.message.to_lowercase();
    assert!(message.contains("byte"), "{error:?}");
    assert!(message.contains("maxstreambytes"), "{error:?}");
    assert!(sink.tool_calls.is_empty());
    assert_eq!(
        endpoint.request_count(),
        1,
        "a bound that fired is not a retry"
    );
}

#[cfg(feature = "retry")]
#[tokio::test]
async fn a_transient_status_is_retried_once_within_the_caller_s_budget() {
    let endpoint = Endpoint::script(vec![
        Reply::Status(500, "{}".to_string()),
        Reply::Sse(text_stream()),
    ])
    .await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let outcome = outcome.expect("the second attempt answers");
    assert_eq!(endpoint.request_count(), 2);
    assert_eq!(outcome.attempts, 2, "the attempt count is the wire count");
}

#[tokio::test]
async fn a_request_allowed_no_attempt_sends_nothing() {
    let endpoint = Endpoint::start(Reply::Sse(text_stream())).await;
    let mut ask = request();
    ask.attempts_remaining = 0;
    let (outcome, _) = run(&endpoint.provider(), ask).await;
    let error = outcome.expect_err("no attempt allowed is not an attempt");
    assert_eq!(error.class, ProviderErrorClass::Internal);
    assert_eq!(endpoint.request_count(), 0);
}

#[tokio::test]
async fn a_stalled_endpoint_is_bounded_by_the_caller_s_deadline() {
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let address = listener.local_addr().expect("address");
    tokio::spawn(async move {
        loop {
            let Ok((mut stream, _)) = listener.accept().await else {
                return;
            };
            // Accept and say nothing at all.
            let mut chunk = [0u8; 1_024];
            let _ = stream.read(&mut chunk).await;
            tokio::time::sleep(Duration::from_secs(30)).await;
        }
    });
    let provider = Arc::new(provider_for(&format!("http://{address}/v1")));
    let mut ask = request();
    ask.deadline_ms = Some(150);
    let (outcome, _) = run(&provider, ask).await;
    let error = outcome.expect_err("a stalled endpoint does not outlive the deadline");
    assert!(
        error.deadline_exceeded,
        "the caller's own deadline is the fact, not the endpoint's timeout: {error:?}"
    );
}

#[test]
fn every_error_leaves_through_the_redacting_constructor() {
    let source = include_str!("../src/responses.rs");
    let production = source
        .split("#[cfg(test)]")
        .next()
        .expect("the module body");
    assert_eq!(
        production.matches("ProviderError::new(").count(),
        1,
        "a second `ProviderError::new(` is a second exit that can forget to redact"
    );
}

#[test]
fn no_capability_is_read_from_a_model_name() {
    // The rule W8-IMG paid for: a model *name* is not a capability source. If anything here
    // read the id, the wire would disagree with the declaration.
    let source = include_str!("../src/responses.rs");
    let production = source
        .split("#[cfg(test)]")
        .next()
        .expect("the module body");
    for forbidden in [
        "model_id.starts_with",
        "model_id.contains",
        "model_id.split",
        "model_id.to_lowercase",
        "starts_with(\"gpt",
        "contains(\"gpt",
        "starts_with(\"o1",
        "starts_with(\"o3",
    ] {
        assert!(
            !production.contains(forbidden),
            "a capability must not be read from a model name: found {forbidden}"
        );
    }
}

#[test]
fn the_wire_spellings_this_protocol_owns_are_stated_in_the_source() {
    // Four spellings that a copy of the Chat Completions body would get wrong. Naming them
    // here means a future edit that "aligns" the two protocols fails this test instead of the
    // endpoint.
    let source = include_str!("../src/responses.rs");
    assert!(source.contains("\"max_output_tokens\""));
    assert!(source.contains("\"instructions\""));
    assert!(source.contains("\"call_id\""));
    assert!(source.contains("\"function_call_output\""));
    // And the two shapes that belong to Chat Completions are not written by this adapter.
    let production = source
        .split("#[cfg(test)]")
        .next()
        .expect("the module body");
    assert!(
        !production.contains("\"tool_calls\""),
        "`tool_calls` is the Chat Completions shape, not this one"
    );
    assert!(
        !production.contains("\"chat/completions\""),
        "this adapter speaks to the responses path"
    );
}

#[test]
fn the_declared_window_is_read_from_the_config_and_never_defaulted() {
    let provider = provider_for("https://api.example.invalid/v1");
    assert_eq!(
        provider.model_limits(),
        Some(LIMITS),
        "the window is a declaration the provider hands over, not a guess"
    );
    assert_eq!(
        provider.reasoning_downgrade_support(),
        CapabilityState::Unknown,
        "an undeclared dialect does not claim it can express a downgrade"
    );
    assert_eq!(
        ResponsesThinking::Unsupported.capability(),
        CapabilityState::Unsupported,
        "an endpoint with no such field says so instead of sending a placeholder"
    );
}

#[test]
fn the_body_this_adapter_builds_is_the_one_the_fixture_asserts() {
    // The body-level contract, asserted without a socket: a golden for this protocol's
    // encoder, so a change to it is a wire change with its own evidence.
    let provider = provider_for("https://api.example.invalid/v1");
    let mut ask = request();
    ask.tools = vec![tool_declaration()];
    let body = body_for(&provider, &ask);
    assert_eq!(
        serde_json::to_string(&body).expect("body is JSON"),
        concat!(
            r#"{"input":[{"content":[{"text":"hi","type":"input_text"}],"role":"user"}],"#,
            r#""max_output_tokens":256,"model":"responses-loopback","store":false,"#,
            r#""stream":true,"#,
            r#""tools":[{"description":"read a file","name":"fs_read","#,
            r#""parameters":{"properties":{"path":{"type":"string"}},"required":["path"],"type":"object"},"#,
            r#""type":"function"}]}"#
        )
    );
}

// ---------------------------------------------------------------------------
// Envelopes this adapter does not know (a real proxy's metadata events)
// ---------------------------------------------------------------------------

#[tokio::test]
async fn an_unknown_envelope_with_no_content_key_is_counted_not_refused() {
    // The production proxy this adapter talks to emits its own metadata events before
    // `response.created` (`response.metadata`, `codex.response.metadata`, carrying response
    // headers and nothing else). Refusing them refused a stream that lost nothing.
    let body = [
        event(
            "codex.response.metadata",
            r#"{"type":"codex.response.metadata","sequence_number":1,"headers":{"x-codex-turn-state":"opaque"}}"#,
        ),
        event(
            "response.metadata",
            r#"{"type":"response.metadata","sequence_number":2,"response_id":"resp_1","metadata":{"openai_chatgpt_moderation_metadata":{"prompt":{},"generation":{},"tool_call":{},"tool_response":{}}}}"#,
        ),
        event(
            "response.output_text.delta",
            r#"{"type":"response.output_text.delta","output_index":0,"delta":"ok"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let outcome = outcome.expect("metadata carried no answer content, so nothing was lost");
    assert_eq!(outcome.text, "ok");
}

#[tokio::test]
async fn an_unknown_event_that_carries_an_item_is_still_refused() {
    // The other half of the rule: the envelope exemption is about carrying no content, not
    // about the name. An event that names an item could be answer content.
    let body = [
        event(
            "response.something_new",
            r#"{"type":"response.something_new","item":{"type":"message","content":[{"type":"output_text","text":"hidden"}]}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("an unknown item-bearing event is a refusal");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(
        error.message.contains("response.something_new"),
        "{error:?}"
    );
}

// ---------------------------------------------------------------------------
// AuthMode::None on this wire
// ---------------------------------------------------------------------------

fn provider_without_key(base_url: &str) -> ResponsesProvider {
    ResponsesProvider::without_key(
        ResponsesConfig::new(base_url, MODEL, LIMITS).with_auth_mode(pet_providers::AuthMode::None),
    )
    .expect("a none connection builds without a key")
}

#[tokio::test]
async fn a_none_connection_sends_no_authorization_header_on_this_wire() {
    // The control for the header assertion is `the_bearer_default_still_sends_its_header`
    // below: same endpoint, same request, one different mode.
    let endpoint = Endpoint::start(Reply::Sse(text_stream())).await;
    let provider = Arc::new(provider_without_key(&endpoint.api_base()));
    let (outcome, _) = run(&provider, request()).await;
    let outcome = outcome.expect("the loopback endpoint answers");
    assert!(!outcome.text.is_empty());

    let captured = endpoint.captured();
    assert_eq!(captured.len(), 1);
    assert_eq!(captured[0].target, "/v1/responses");
    assert!(
        !captured[0].head.contains("authorization"),
        "a `none` connection must not send a credential header:\n{}",
        captured[0].head
    );
}

#[tokio::test]
async fn the_bearer_default_still_sends_its_header_on_this_wire() {
    let endpoint = Endpoint::start(Reply::Sse(text_stream())).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    outcome.expect("the loopback endpoint answers");
    let captured = endpoint.captured();
    assert!(
        captured[0]
            .head
            .contains("authorization: bearer not-a-real-key"),
        "the unchanged default still sends its bearer token:\n{}",
        captured[0].head
    );
}

#[tokio::test]
async fn a_none_connection_carries_the_tool_result_back_without_a_header() {
    // The whole path the reporting driver walks: a `none` connection asks for a tool, the
    // answer's `call_id` comes back as the second request's `function_call_output`, and no
    // request in the round carries a credential header.
    let first = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","id":"fc_1","call_id":"call_9","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.function_call_arguments.done",
            r#"{"type":"response.function_call_arguments.done","output_index":0,"arguments":"{\"path\":\"notes.txt\"}"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r1","status":"completed","output":[{"type":"function_call","id":"fc_1","call_id":"call_9","name":"fs_read","arguments":"{\"path\":\"notes.txt\"}"}],"usage":{"input_tokens":3,"output_tokens":4,"total_tokens":7}}}"#,
        ),
    ]
    .concat();
    let second = [
        event(
            "response.output_text.delta",
            r#"{"type":"response.output_text.delta","output_index":0,"delta":"the note is blue"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r2","status":"completed","output":[{"type":"message","id":"m","role":"assistant","content":[{"type":"output_text","text":"the note is blue"}]}],"usage":{"input_tokens":9,"output_tokens":5,"total_tokens":14}}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::script(vec![Reply::Sse(first), Reply::Sse(second)]).await;
    let provider = Arc::new(provider_without_key(&endpoint.api_base()));

    let mut ask = request();
    ask.tools = vec![tool_declaration()];
    let (outcome, _) = run(&provider, ask).await;
    let outcome = outcome.expect("the first round completes");
    assert_eq!(
        outcome.tool_calls.len(),
        1,
        "the endpoint's call reached the loop"
    );
    // The id the harness pairs with is its own operation id: `ToolCallDraft` carries an
    // index and the loop assigns the id. This adapter sends that id back as `call_id`, not
    // the endpoint's `call_9` — with `store: false` the whole history travels, so both halves
    // of the pair restate the same id and the endpoint needs no memory of its own.
    let call_id = "operation:1-1".to_string();

    let mut followup = request();
    followup.tools = vec![tool_declaration()];
    followup.messages = vec![
        ChatMessage::new(Role::User, "read notes.txt"),
        ChatMessage::new(Role::Assistant, "").with_tool_calls(vec![WireToolCall {
            id: call_id.clone(),
            name: "fs.read".to_string(),
            arguments: r#"{"path":"notes.txt"}"#.to_string(),
        }]),
        ChatMessage::new(Role::Tool, "blue").answering(call_id.clone()),
    ];
    let (outcome, _) = run(&provider, followup).await;
    let outcome = outcome.expect("the second round completes");
    assert_eq!(outcome.text, "the note is blue");

    let captured = endpoint.captured();
    assert_eq!(captured.len(), 2);
    let items = captured[1].json()["input"]
        .as_array()
        .expect("input items")
        .clone();
    let output = items
        .iter()
        .find(|item| item["type"] == "function_call_output")
        .expect("the tool result is on the second request");
    assert_eq!(output["call_id"], call_id);
    assert_eq!(output["output"], "blue");
    for (index, request) in captured.iter().enumerate() {
        assert!(
            !request.head.contains("authorization"),
            "request {index} carried a credential header the mode said not to send:\n{}",
            request.head
        );
    }
}

#[test]
fn a_none_config_with_a_key_and_a_bearer_config_without_one_are_both_refused() {
    let base = "http://127.0.0.1:9/v1";
    let keyed_none =
        ResponsesConfig::new(base, MODEL, LIMITS).with_auth_mode(pet_providers::AuthMode::None);
    assert!(
        ResponsesProvider::with_key(keyed_none, "sk-test").is_none(),
        "`none` is the statement about what may travel; a key could not be honoured"
    );
    let unkeyed_bearer = ResponsesConfig::new(base, MODEL, LIMITS);
    assert!(
        ResponsesProvider::without_key(unkeyed_bearer).is_none(),
        "a bearer provider with no key must not exist as a half-working object"
    );
    assert!(
        ResponsesProvider::from_env(
            ResponsesConfig::new(base, MODEL, LIMITS).with_auth_mode(pet_providers::AuthMode::None)
        )
        .is_some(),
        "`none` reads no environment variable at all"
    );
}

#[tokio::test]
async fn an_unknown_event_with_nested_output_is_refused() {
    // Absence of the top-level content keys proves nothing: an unknown event can carry the
    // answer one level down, and ignoring it would report a shorter answer than the model
    // made. The name is unknown, so it is refused whatever its shape.
    let body = [
        event(
            "response.something_new",
            r#"{"type":"response.something_new","response":{"output":[{"type":"message","content":[{"type":"output_text","text":"hidden"}]}]}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("an unknown event is a refusal, nested or not");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(
        error.message.contains("response.something_new"),
        "{error:?}"
    );
}

#[tokio::test]
async fn an_unknown_error_event_is_refused_rather_than_counted_away() {
    // `error` is a top-level key but not one of the content keys the old rule looked at, so a
    // vendor error with no `type` in the table used to vanish. It is refused, and the refusal
    // keeps the event's own name so the cause is visible.
    let body = [
        event(
            "codex.response.error",
            r#"{"type":"codex.response.error","error":{"code":"E1","message":"upstream said no"}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a vendor error event is not an envelope");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(error.message.contains("codex.response.error"), "{error:?}");
}

#[tokio::test]
async fn a_metadata_envelope_with_an_extra_payload_is_refused() {
    // The allow-list is about the name *and* the shape: a known metadata event that starts
    // carrying content is an unknown event again.
    let body = [
        event(
            "codex.response.metadata",
            r#"{"type":"codex.response.metadata","sequence_number":1,"headers":{},"item":{"type":"message","content":[{"type":"output_text","text":"hidden"}]}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a metadata event with an item is not metadata");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(
        error.message.contains("codex.response.metadata"),
        "the refusal names the event: {error:?}"
    );
}

// ---------------------------------------------------------------------------
// Argument fragments: association, and what a snapshot may not erase
// ---------------------------------------------------------------------------

#[tokio::test]
async fn two_interleaved_calls_keep_their_own_arguments_when_the_terminal_omits_them() {
    // Two calls announced at indices 0 and 1, fragments interleaved, `done` events carrying
    // each string, and a terminal array that restates the items **without** `arguments`. The
    // announcement's `"arguments": ""` and the terminal's silence must not touch what the
    // fragments built.
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","id":"fc_a","call_id":"operation:1-a","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":1,"item":{"type":"function_call","id":"fc_b","call_id":"operation:1-b","name":"memory_search","arguments":""}}"#,
        ),
        event(
            "response.function_call_arguments.delta",
            r#"{"type":"response.function_call_arguments.delta","output_index":0,"call_id":"operation:1-a","delta":"{\"path\":"}"#,
        ),
        event(
            "response.function_call_arguments.delta",
            r#"{"type":"response.function_call_arguments.delta","output_index":1,"call_id":"operation:1-b","delta":"{\"query\":"}"#,
        ),
        event(
            "response.function_call_arguments.delta",
            r#"{"type":"response.function_call_arguments.delta","output_index":0,"call_id":"operation:1-a","delta":"\"a.txt\"}"}"#,
        ),
        event(
            "response.function_call_arguments.done",
            r#"{"type":"response.function_call_arguments.done","output_index":0,"call_id":"operation:1-a","arguments":"{\"path\":\"a.txt\"}"}"#,
        ),
        event(
            "response.function_call_arguments.done",
            r#"{"type":"response.function_call_arguments.done","output_index":1,"call_id":"operation:1-b","arguments":"{\"query\":\"blue\"}"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[{"type":"function_call","id":"fc_a","call_id":"operation:1-a","name":"fs_read"},{"type":"function_call","id":"fc_b","call_id":"operation:1-b","name":"memory_search"}]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let mut ask = request();
    ask.tools = vec![
        tool_declaration(),
        ToolDeclaration {
            name: "memory.search".to_string(),
            description: "search memory".to_string(),
            parameters: serde_json::json!({
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
            }),
        },
    ];
    let (outcome, _) = run(&endpoint.provider(), ask).await;
    let outcome = outcome.expect("both calls are complete");
    assert_eq!(outcome.tool_calls.len(), 2, "one dispatch per call_id");
    let first = &outcome.tool_calls[0];
    let second = &outcome.tool_calls[1];
    assert_eq!(first.tool_name, "fs.read");
    assert_eq!(first.arguments, serde_json::json!({"path": "a.txt"}));
    assert_eq!(second.tool_name, "memory.search");
    assert_eq!(second.arguments, serde_json::json!({"query": "blue"}));
}

#[tokio::test]
async fn a_terminal_snapshot_without_arguments_does_not_clear_the_joined_string() {
    // No `done` event at all: the fragments are all the endpoint ever sent, and the terminal
    // restates the item with no `arguments`. Clearing here would dispatch `{}` — a tool that
    // was asked to read a file would run with no path.
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","id":"fc","call_id":"operation:1-c","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.function_call_arguments.delta",
            r#"{"type":"response.function_call_arguments.delta","output_index":0,"call_id":"operation:1-c","delta":"{\"path\":\"b.txt\"}"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[{"type":"function_call","id":"fc","call_id":"operation:1-c","name":"fs_read"}]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let mut ask = request();
    ask.tools = vec![tool_declaration()];
    let (outcome, _) = run(&endpoint.provider(), ask).await;
    let outcome = outcome.expect("the joined arguments are all the endpoint sent");
    assert_eq!(outcome.tool_calls.len(), 1);
    assert_eq!(
        outcome.tool_calls[0].arguments,
        serde_json::json!({"path": "b.txt"}),
        "a silent terminal does not erase what the deltas stated"
    );
}

#[tokio::test]
async fn an_argument_fragment_with_no_identity_is_refused() {
    // No `output_index` and no `call_id`: the old code defaulted the index to 0 and attached
    // the fragment to whatever happened to be there.
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","id":"fc","call_id":"operation:1-d","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.function_call_arguments.delta",
            r#"{"type":"response.function_call_arguments.delta","delta":"{\"path\":\"x\"}"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a fragment that names nothing cannot be attached");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(
        error.message.contains("neither an announced output_index"),
        "{error:?}"
    );
}

#[tokio::test]
async fn an_argument_fragment_for_another_call_than_its_index_is_refused() {
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","id":"fc","call_id":"operation:1-e","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.function_call_arguments.delta",
            r#"{"type":"response.function_call_arguments.delta","output_index":0,"call_id":"operation:9-z","delta":"{}"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("two identities that disagree are not a call");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(error.message.contains("operation:9-z"), "{error:?}");
}

#[tokio::test]
async fn an_argument_fragment_without_an_index_is_attached_by_its_call_id() {
    // The safe half of the same rule: with no index but a call_id that matches exactly one
    // announced call, the association is not ambiguous.
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","id":"fc","call_id":"operation:1-f","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.function_call_arguments.delta",
            r#"{"type":"response.function_call_arguments.delta","call_id":"operation:1-f","delta":"{\"path\":\"c.txt\"}"}"#,
        ),
        event(
            "response.function_call_arguments.done",
            r#"{"type":"response.function_call_arguments.done","call_id":"operation:1-f","arguments":"{\"path\":\"c.txt\"}"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let mut ask = request();
    ask.tools = vec![tool_declaration()];
    let (outcome, _) = run(&endpoint.provider(), ask).await;
    let outcome = outcome.expect("the call_id is a verified identity");
    assert_eq!(outcome.tool_calls.len(), 1);
    assert_eq!(
        outcome.tool_calls[0].arguments,
        serde_json::json!({"path": "c.txt"})
    );
}

#[tokio::test]
async fn a_metadata_envelope_with_the_wrong_value_shape_is_refused() {
    // The allow-list is name *and* shape: `metadata` is an object on this endpoint, and a
    // string there would be a payload nobody has verified.
    let body = [
        event(
            "response.metadata",
            r#"{"type":"response.metadata","sequence_number":3,"response_id":"resp_1","metadata":"answer text"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a metadata event of an unknown shape is unknown again");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(error.message.contains("response.metadata"), "{error:?}");
}

#[tokio::test]
async fn a_metadata_envelope_missing_its_required_fields_is_refused() {
    // "Only known keys" is not enough: the envelope has required fields, and one that omits
    // them is not the event this adapter has verified.
    let body = [
        event(
            "response.metadata",
            r#"{"type":"response.metadata","sequence_number":1}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("an incomplete metadata envelope is not metadata");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(error.message.contains("response.metadata"), "{error:?}");
}

#[tokio::test]
async fn a_metadata_envelope_with_an_unknown_nested_group_is_refused() {
    // The nested moderation payload has a closed set of groups. An `error` growing inside it
    // would otherwise be dropped exactly like a top-level one.
    let body = [
        event(
            "response.metadata",
            r#"{"type":"response.metadata","sequence_number":1,"response_id":"resp_1","metadata":{"openai_chatgpt_moderation_metadata":{"prompt":{},"error":{"code":"E1"}}}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a new nested payload is not metadata");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
}

#[tokio::test]
async fn a_metadata_envelope_whose_headers_are_not_strings_is_refused() {
    let body = [
        event(
            "codex.response.metadata",
            r#"{"type":"codex.response.metadata","sequence_number":1,"headers":{"x-count":7}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a header that is not a string is not the known shape");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
}

#[tokio::test]
async fn a_call_announcement_without_an_index_is_refused() {
    // The old code defaulted the position to 0 and could hand item 0's slot to this call.
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","item":{"type":"function_call","id":"fc","call_id":"operation:1-g","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a call with no announced position cannot be placed");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(error.message.contains("no output_index"), "{error:?}");
}

#[tokio::test]
async fn two_calls_announced_at_one_index_are_refused() {
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","id":"fc_a","call_id":"operation:1-h","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","id":"fc_b","call_id":"operation:1-i","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("two calls at one position is a broken book");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(
        error.message.contains("two calls are announced"),
        "{error:?}"
    );
}

#[tokio::test]
async fn a_terminal_array_does_not_overwrite_the_call_that_sits_at_that_number() {
    // The terminal array's positions are its own; a new call listed at position 0 must not
    // replace the call the stream already announced at `output_index` 0.
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","id":"fc_a","call_id":"operation:1-j","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.function_call_arguments.done",
            r#"{"type":"response.function_call_arguments.done","output_index":0,"call_id":"operation:1-j","arguments":"{\"path\":\"a.txt\"}"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[{"type":"function_call","id":"fc_b","call_id":"operation:1-k","name":"fs_read","arguments":"{\"path\":\"b.txt\"}"}]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let mut ask = request();
    ask.tools = vec![tool_declaration()];
    let (outcome, sink) = run(&endpoint.provider(), ask).await;
    let outcome = outcome.expect("both calls are real");
    assert_eq!(
        outcome.tool_calls.len(),
        2,
        "the announced call is not replaced"
    );
    let arguments: Vec<_> = outcome
        .tool_calls
        .iter()
        .map(|call| call.arguments.clone())
        .collect();
    assert!(arguments.contains(&serde_json::json!({"path": "a.txt"})));
    assert!(arguments.contains(&serde_json::json!({"path": "b.txt"})));
    assert_eq!(sink.tool_calls.len(), 2);
}

#[tokio::test]
async fn a_moderation_payload_with_an_error_inside_a_group_is_refused() {
    // The top-level shape is verified; this pins the next layer. `prompt` may hold `omnimod`
    // and nothing else, and an `error` growing inside it is a payload nobody has seen.
    let body = [
        event(
            "response.metadata",
            r#"{"type":"response.metadata","sequence_number":1,"response_id":"resp_1","metadata":{"openai_chatgpt_moderation_metadata":{"prompt":{"error":{"code":"E1"}}}}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("an error inside a known group is not metadata");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
}

#[tokio::test]
async fn a_moderation_result_with_an_unknown_field_or_non_boolean_flag_is_refused() {
    let unknown = [
        event(
            "response.metadata",
            r#"{"type":"response.metadata","sequence_number":1,"response_id":"resp_1","metadata":{"openai_chatgpt_moderation_metadata":{"prompt":{"omnimod":{"outputs":[{"results":[{"error":"boom"}]}]}}}}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(unknown)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    outcome.expect_err("a result carrying an error is unknown");

    let bad_flag = [
        event(
            "response.metadata",
            r#"{"type":"response.metadata","sequence_number":1,"response_id":"resp_1","metadata":{"openai_chatgpt_moderation_metadata":{"prompt":{"omnimod":{"outputs":[{"results":[{"category_flags":{"A1":true},"is_blocked":"no"}]}]}}}}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(bad_flag)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    outcome.expect_err("`is_blocked` is a boolean or the payload is unknown");
}

#[tokio::test]
async fn the_verified_moderation_shapes_are_accepted() {
    // Both variants this endpoint has been observed to send: `is_blocked` inside a result,
    // and `is_blocked` beside `results` on the output. The second is the shape a narrower
    // first allow-list refused on a live turn.
    for metadata in [
        r#"{"openai_chatgpt_moderation_metadata":{"prompt":{"omnimod":{"protection_type":"omnimod","outputs":[{"results":[{"category_flags":{"A1":false,"REFUSED":false},"is_blocked":false}]}]}},"generation":{},"tool_call":{},"tool_response":{}}}"#,
        r#"{"openai_chatgpt_moderation_metadata":{"prompt":{"omnimod":{"protection_type":"omnimod","outputs":[{"results":[{"category_flags":{"A1":false,"REFUSED":false}}],"is_blocked":false}]}},"generation":{},"tool_call":{},"tool_response":{}}}"#,
    ] {
        let payload = format!(
            r#"{{"type":"response.metadata","sequence_number":4,"response_id":"resp_1","metadata":{metadata}}}"#
        );
        let body = [
            event("response.metadata", &payload),
            event(
                "response.output_text.delta",
                r#"{"type":"response.output_text.delta","output_index":0,"delta":"ok"}"#,
            ),
            event(
                "response.completed",
                r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
            ),
        ]
        .concat();
        let endpoint = Endpoint::start(Reply::Sse(body)).await;
        let (outcome, _) = run(&endpoint.provider(), request()).await;
        let outcome = outcome.expect("the observed moderation payload is the known shape");
        assert_eq!(outcome.text, "ok");
    }
}

#[tokio::test]
async fn a_moderation_output_with_an_unknown_key_is_refused() {
    let body = [
        event(
            "response.metadata",
            r#"{"type":"response.metadata","sequence_number":1,"response_id":"resp_1","metadata":{"openai_chatgpt_moderation_metadata":{"prompt":{"omnimod":{"outputs":[{"results":[],"error":"boom"}]}}}}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    outcome.expect_err("an output carrying an error is unknown");
}

#[tokio::test]
async fn a_repeated_announcement_without_an_index_is_refused() {
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","id":"fc","call_id":"operation:1-l","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","item":{"type":"function_call","id":"fc","call_id":"operation:1-l","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("the repeat cannot be reconciled without an index");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(error.message.contains("repeated announcement"), "{error:?}");
}

#[tokio::test]
async fn a_repeated_announcement_at_another_index_is_refused() {
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","id":"fc","call_id":"operation:1-m","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":1,"item":{"type":"function_call","id":"fc","call_id":"operation:1-m","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("one call_id cannot sit at two positions");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(error.message.contains("first appeared at 0"), "{error:?}");
}

#[tokio::test]
async fn one_call_id_with_two_names_is_refused() {
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","id":"fc","call_id":"operation:1-n","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[{"type":"function_call","id":"fc","call_id":"operation:1-n","name":"memory_search","arguments":"{}"}]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a call is one tool, not two");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(error.message.contains("stated as"), "{error:?}");
}

#[tokio::test]
async fn a_fragment_with_an_unannounced_index_is_refused_even_with_a_known_call_id() {
    // The call id matches call A, but output item 7 was never announced as a call. Taking the
    // id and dismissing the position as a typo would pick one of two contradicting statements.
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","id":"fc_a","call_id":"operation:1-o","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.function_call_arguments.delta",
            r#"{"type":"response.function_call_arguments.delta","output_index":7,"call_id":"operation:1-o","delta":"{\"path\":\"x\"}"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a position nobody announced is not a typo to ignore");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(error.message.contains("output item 7"), "{error:?}");
}

#[tokio::test]
async fn an_output_index_that_is_not_an_integer_is_refused_not_treated_as_absent() {
    // `"7"` is a statement this protocol cannot read. Reading it as "no index" would let a
    // malformed event be accepted as an event without a position.
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":"7","item":{"type":"function_call","id":"fc","call_id":"operation:1-p","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a string index is malformed, not missing");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(error.message.contains("output_index"), "{error:?}");
}

#[tokio::test]
async fn an_argument_fragment_with_a_non_integer_index_is_refused() {
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","id":"fc","call_id":"operation:1-q","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.function_call_arguments.delta",
            r#"{"type":"response.function_call_arguments.delta","output_index":"0","call_id":"operation:1-q","delta":"{}"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a fragment stating its position as a string is malformed");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(error.message.contains("output_index"), "{error:?}");
}

#[tokio::test]
async fn a_text_delta_whose_index_is_a_string_is_refused_before_any_text_arrives() {
    // The text is the answer itself: a malformed position must stop the event *before* its
    // characters reach the sink, otherwise a broken stream could still deliver a sentence.
    let body = [
        event(
            "response.created",
            r#"{"type":"response.created","response":{"id":"r","status":"in_progress","output":[]}}"#,
        ),
        event(
            "response.output_text.delta",
            r#"{"type":"response.output_text.delta","output_index":"7","delta":"leaked sentence"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, sink) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a string index is malformed");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(error.message.contains("output_index"), "{error:?}");
    assert!(
        sink.text.is_empty(),
        "the delta's text must not be delivered: {:?}",
        sink.text
    );
}

#[tokio::test]
async fn a_text_done_event_whose_index_is_a_string_is_refused_before_any_text_arrives() {
    // An endpoint that sent no delta carries its whole answer in `output_text.done`; that
    // path must be guarded the same way.
    let body = [
        event(
            "response.created",
            r#"{"type":"response.created","response":{"id":"r","status":"in_progress","output":[]}}"#,
        ),
        event(
            "response.output_text.done",
            r#"{"type":"response.output_text.done","output_index":"0","text":"leaked sentence"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, sink) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a string index is malformed");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(sink.text.is_empty(), "{:?}", sink.text);
}

#[tokio::test]
async fn a_text_delta_whose_index_belongs_to_another_item_is_refused_before_any_text() {
    // The index is a valid integer — but it is the position of a different message. The item
    // it names was announced at 0, so the delta's 1 is a contradiction, and its text must not
    // reach the sink.
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"message","id":"msg_1","role":"assistant","content":[]}}"#,
        ),
        event(
            "response.output_text.delta",
            r#"{"type":"response.output_text.delta","output_index":1,"item_id":"msg_1","delta":"leaked sentence"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, sink) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a text event at another item's position is a refusal");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(
        error.message.contains("msg_1") && error.message.contains("announced at 0"),
        "{error:?}"
    );
    assert!(
        sink.text.is_empty(),
        "no text is delivered: {:?}",
        sink.text
    );
}

#[tokio::test]
async fn a_text_done_event_whose_index_belongs_to_another_item_is_refused_before_any_text() {
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"message","id":"msg_1","role":"assistant","content":[]}}"#,
        ),
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":1,"item":{"type":"message","id":"msg_2","role":"assistant","content":[]}}"#,
        ),
        event(
            "response.output_text.done",
            r#"{"type":"response.output_text.done","output_index":1,"item_id":"msg_1","text":"leaked sentence"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, sink) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a `done` at another item's position is a refusal");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(
        sink.text.is_empty(),
        "no text is delivered: {:?}",
        sink.text
    );
}

#[tokio::test]
async fn a_text_delta_at_its_own_announced_position_still_delivers() {
    // The control: the ownership check must not refuse the ordinary case.
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"message","id":"msg_1","role":"assistant","content":[]}}"#,
        ),
        event(
            "response.output_text.delta",
            r#"{"type":"response.output_text.delta","output_index":0,"item_id":"msg_1","delta":"delivered"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, sink) = run(&endpoint.provider(), request()).await;
    let outcome = outcome.expect("the ordinary case still answers");
    assert_eq!(outcome.text, "delivered");
    assert_eq!(sink.text, "delivered");
}

#[tokio::test]
async fn two_message_ids_at_one_output_item_are_refused() {
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"message","id":"msg_1","role":"assistant","content":[]}}"#,
        ),
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"message","id":"msg_2","role":"assistant","content":[]}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("one position cannot hold two messages");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(error.message.contains("announced for"), "{error:?}");
}

#[tokio::test]
async fn one_message_id_at_two_output_items_is_refused() {
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"message","id":"msg_1","role":"assistant","content":[]}}"#,
        ),
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":1,"item":{"type":"message","id":"msg_1","role":"assistant","content":[]}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("one message cannot sit at two positions");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(
        error.message.contains("announced at output item 0"),
        "{error:?}"
    );
}

#[tokio::test]
async fn text_after_a_conflicting_pairing_delivers_nothing() {
    // The first delta is delivered (the stream was well-formed so far); once the pairing
    // contradicts itself, the rest of the stream is refused and nothing else reaches the sink.
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"message","id":"msg_1","role":"assistant","content":[]}}"#,
        ),
        event(
            "response.output_text.delta",
            r#"{"type":"response.output_text.delta","output_index":0,"item_id":"msg_1","delta":"first"}"#,
        ),
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"message","id":"msg_2","role":"assistant","content":[]}}"#,
        ),
        event(
            "response.output_text.delta",
            r#"{"type":"response.output_text.delta","output_index":0,"item_id":"msg_2","delta":"leaked"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, sink) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("the conflicting pairing is a refusal");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert_eq!(sink.text, "first", "nothing after the refusal is delivered");
}

#[tokio::test]
async fn the_same_pair_announced_twice_is_idempotent() {
    // The control: `added` then `done` for the same item at the same position is the ordinary
    // case and must not be read as a conflict.
    let body = [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"message","id":"msg_1","role":"assistant","content":[]}}"#,
        ),
        event(
            "response.output_item.done",
            r#"{"type":"response.output_item.done","output_index":0,"item":{"type":"message","id":"msg_1","role":"assistant","content":[{"type":"output_text","text":"ok"}]}}"#,
        ),
        event(
            "response.output_text.delta",
            r#"{"type":"response.output_text.delta","output_index":0,"item_id":"msg_1","delta":"ok"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, sink) = run(&endpoint.provider(), request()).await;
    let outcome = outcome.expect("the same pair twice is not a conflict");
    assert_eq!(outcome.text, "ok");
    assert_eq!(sink.text, "ok");
}

#[tokio::test]
async fn the_live_matrix_moderation_shapes_are_accepted() {
    // The two shapes the 2026-12-10 matrix found missing: a fifth `commentary` group (always
    // empty) and a `wellbeing` detector whose results carry `labels` and `_modapi_scores`.
    // Refusing them turned whole `completed` answers into provider errors.
    let body = [
        event(
            "response.metadata",
            r#"{"type":"response.metadata","sequence_number":9,"response_id":"resp_1","metadata":{"openai_chatgpt_moderation_metadata":{"prompt":{"omnimod":{"protection_type":"omnimod","outputs":[{"results":[{"category_flags":{"A1":false,"REFUSED":false}}],"is_blocked":false}]},"wellbeing":{"protection_type":"wellbeing","outputs":[{"is_blocked":false,"results":[{"labels":[],"_modapi_scores":{"VISION-S1":0.0726,"U-S1":0.000197,"U-KNV2":0.00757}}]}]}},"generation":{},"tool_call":{},"tool_response":{},"commentary":{}}}}"#,
        ),
        event(
            "response.output_text.delta",
            r#"{"type":"response.output_text.delta","output_index":0,"delta":"ok"}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let outcome = outcome.expect("the observed moderation shapes are known");
    assert_eq!(outcome.text, "ok");
}

#[tokio::test]
async fn a_commentary_group_that_grew_a_payload_is_refused() {
    // `commentary` is only ever an empty object; a payload inside it is a shape nobody has
    // verified.
    let body = [
        event(
            "response.metadata",
            r#"{"type":"response.metadata","sequence_number":1,"response_id":"resp_1","metadata":{"openai_chatgpt_moderation_metadata":{"prompt":{},"commentary":{"omnimod":{}}}}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    outcome.expect_err("a non-empty commentary group is unknown");
}

#[tokio::test]
async fn a_wellbeing_result_with_an_unknown_field_is_refused() {
    let body = [
        event(
            "response.metadata",
            r#"{"type":"response.metadata","sequence_number":1,"response_id":"resp_1","metadata":{"openai_chatgpt_moderation_metadata":{"prompt":{"wellbeing":{"protection_type":"wellbeing","outputs":[{"results":[{"labels":[],"_modapi_scores":{},"error":"boom"}]}]}}}}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = match outcome {
        Err(error) => error,
        Ok(_) => panic!("an error inside a wellbeing result must be refused"),
    };
    assert_eq!(
        error.class,
        ProviderErrorClass::Protocol,
        "an unknown wellbeing field is a protocol refusal: {error:?}"
    );
}

#[tokio::test]
async fn a_wellbeing_result_whose_scores_or_labels_have_the_wrong_shape_is_refused() {
    // scores must be numbers
    let scores = [
        event(
            "response.metadata",
            r#"{"type":"response.metadata","sequence_number":1,"response_id":"resp_1","metadata":{"openai_chatgpt_moderation_metadata":{"prompt":{"wellbeing":{"outputs":[{"results":[{"labels":[],"_modapi_scores":{"U-S1":"high"}}]}]}}}}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(scores)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = match outcome {
        Err(error) => error,
        Ok(_) => panic!("a non-numeric score must be refused"),
    };
    assert_eq!(
        error.class,
        ProviderErrorClass::Protocol,
        "a non-numeric score is a protocol refusal: {error:?}"
    );

    // labels must be an array of strings
    let labels = [
        event(
            "response.metadata",
            r#"{"type":"response.metadata","sequence_number":1,"response_id":"resp_1","metadata":{"openai_chatgpt_moderation_metadata":{"prompt":{"wellbeing":{"outputs":[{"results":[{"labels":"self-harm","_modapi_scores":{}}]}]}}}}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(labels)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = match outcome {
        Err(error) => error,
        Ok(_) => panic!("labels that are not a list must be refused"),
    };
    assert_eq!(
        error.class,
        ProviderErrorClass::Protocol,
        "labels of the wrong type are a protocol refusal: {error:?}"
    );
}

#[tokio::test]
async fn an_unverified_detector_is_refused() {
    let body = [
        event(
            "response.metadata",
            r#"{"type":"response.metadata","sequence_number":1,"response_id":"resp_1","metadata":{"openai_chatgpt_moderation_metadata":{"prompt":{"moderator":{"outputs":[]}}}}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(body)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    outcome.expect_err("a detector nobody has seen is not waved through");
}

#[tokio::test]
async fn a_wellbeing_detector_outside_the_prompt_group_is_refused() {
    // `wellbeing` was only ever observed under `prompt`. A detector this adapter knows is not
    // a detector allowed anywhere.
    for group in ["generation", "tool_call", "tool_response"] {
        let metadata = format!(
            r#"{{"openai_chatgpt_moderation_metadata":{{"prompt":{{}},"{group}":{{"wellbeing":{{"protection_type":"wellbeing","outputs":[{{"results":[{{"labels":[],"_modapi_scores":{{}}}}]}}]}}}}}}}}"#
        );
        let payload = format!(
            r#"{{"type":"response.metadata","sequence_number":1,"response_id":"resp_1","metadata":{metadata}}}"#
        );
        let body = [
            event("response.metadata", &payload),
            event(
                "response.completed",
                r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
            ),
        ]
        .concat();
        let endpoint = Endpoint::start(Reply::Sse(body)).await;
        let (outcome, _) = run(&endpoint.provider(), request()).await;
        let error = match outcome {
            Err(error) => error,
            Ok(_) => panic!("wellbeing under {group:?} must be refused"),
        };
        assert_eq!(error.class, ProviderErrorClass::Protocol, "{error:?}");
    }
}

#[tokio::test]
async fn a_wellbeing_detector_missing_outputs_or_results_is_refused() {
    // no outputs at all
    let no_outputs = [
        event(
            "response.metadata",
            r#"{"type":"response.metadata","sequence_number":1,"response_id":"resp_1","metadata":{"openai_chatgpt_moderation_metadata":{"prompt":{"wellbeing":{"protection_type":"wellbeing"}}}}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(no_outputs)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = match outcome {
        Err(error) => error,
        Ok(_) => panic!("a wellbeing detector with no outputs must be refused"),
    };
    assert_eq!(
        error.class,
        ProviderErrorClass::Protocol,
        "missing `outputs` is a protocol refusal, not another error class: {error:?}"
    );

    // an output with no results
    let no_results = [
        event(
            "response.metadata",
            r#"{"type":"response.metadata","sequence_number":1,"response_id":"resp_1","metadata":{"openai_chatgpt_moderation_metadata":{"prompt":{"wellbeing":{"outputs":[{"is_blocked":false}]}}}}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
        ),
    ]
    .concat();
    let endpoint = Endpoint::start(Reply::Sse(no_results)).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = match outcome {
        Err(error) => error,
        Ok(_) => panic!("a wellbeing output with no results must be refused"),
    };
    assert_eq!(
        error.class,
        ProviderErrorClass::Protocol,
        "missing `results` is a protocol refusal, not another error class: {error:?}"
    );
}

#[tokio::test]
async fn a_wellbeing_result_missing_labels_or_scores_is_refused() {
    for result in [r#"{"labels":[]}"#, r#"{"_modapi_scores":{}}"#] {
        let metadata = format!(
            r#"{{"openai_chatgpt_moderation_metadata":{{"prompt":{{"wellbeing":{{"outputs":[{{"results":[{result}]}}]}}}}}}}}"#
        );
        let payload = format!(
            r#"{{"type":"response.metadata","sequence_number":1,"response_id":"resp_1","metadata":{metadata}}}"#
        );
        let body = [
            event("response.metadata", &payload),
            event(
                "response.completed",
                r#"{"type":"response.completed","response":{"id":"r","status":"completed","output":[]}}"#,
            ),
        ]
        .concat();
        let endpoint = Endpoint::start(Reply::Sse(body)).await;
        let (outcome, _) = run(&endpoint.provider(), request()).await;
        let error = match outcome {
            Err(error) => error,
            Ok(_) => panic!("a wellbeing result missing {result} must be refused"),
        };
        assert_eq!(
            error.class,
            ProviderErrorClass::Protocol,
            "a wellbeing result missing a required field is a protocol refusal: {error:?}"
        );
    }
}
