//! The Gemini GenerateContent adapter, at the provider boundary.
//!
//! Everything here runs against a real `127.0.0.1` fixture: a real socket, a real HTTP
//! request, a real SSE body. No credential, no outside network, nothing in this file can
//! reach a real endpoint.
//!
//! Three things the GenerateContent protocol does **differently from the other two**, and
//! which are therefore the shapes this file is built around:
//!
//! * the answer's completeness is stated by `finishReason`, not by a terminator event, and
//!   a response that carries function calls still says `finishReason: "STOP"` — so the turn
//!   is a tool round because of what the parts contain, not because of what the stop says;
//! * a tool call has **no id** on the wire: it is paired by the declared function name, so a
//!   `functionResponse` whose name does not match the `functionCall` it answers cannot be
//!   built, and the request is refused rather than sent half-paired;
//! * `promptTokenCount` is already the whole prompt (the cached part is reported beside it
//!   as a subset), which is the opposite of the Messages protocol — summing there is right,
//!   summing here double-counts. The two folds are each tested in their own file.
//!
//! The bounds, the retry classes, the framing, the tool-name encoding and the redaction are
//! the *shared* ones ([`pet_providers::sse`], [`pet_providers::transport`],
//! [`pet_providers::retry`]); these tests re-assert them here because a third adapter is
//! exactly where a second copy of a rule would go unnoticed.

// The retry-gated tests are the only users of a few helpers in an ablated build, so
// the dead-code lint is turned off exactly there: silencing it unconditionally would
// also hide a helper the default build stopped using.
#![cfg_attr(not(feature = "retry"), allow(dead_code))]

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use pet_kernel::cancel::CancelToken;
use pet_kernel::ports::{
    CapabilityState, ChatMessage, FinishReason, ImagePart, ModelLimits, Provider, ProviderError,
    ProviderErrorClass, ProviderErrorStage, ProviderRequest, RecordingSink, Role, ToolDeclaration,
    UsageSource, WireToolCall,
};
use pet_providers::gemini::{GeminiConfig, GeminiProvider, GeminiThinking};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

// ---------------------------------------------------------------------------
// A real loopback endpoint
// ---------------------------------------------------------------------------

/// One captured request: the head (lower-cased, for header assertions) and the body.
#[derive(Clone, Debug)]
struct Captured {
    head: String,
    /// The request target as it appeared on the request line, e.g.
    /// `/v1beta/models/m:streamGenerateContent?alt=sse`.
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
    Sse(&'static str),
    /// A `200` with `content-type: application/json` (the non-streaming path).
    Json(&'static str),
    /// A status line plus a body.
    Status(u16, &'static str),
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
                Reply::Status(500, "")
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
                        Reply::Status(status, body) => {
                            let head = match status {
                                429 => "429 Too Many Requests\r\nRetry-After: 1",
                                400 => "400 Bad Request",
                                401 => "401 Unauthorized",
                                403 => "403 Forbidden",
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

    /// The versioned API root this adapter expects (`{base}/v1beta`).
    fn api_base(&self) -> String {
        format!("{}/v1beta", self.base_url)
    }

    fn provider(&self) -> Arc<GeminiProvider> {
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
    // The request line's target is the third whitespace-separated token.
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
    context_window: 1_048_576,
    max_output_tokens: 8_192,
};

const MODEL: &str = "gemini-3.0-loopback";

fn provider_for(base_url: &str) -> GeminiProvider {
    GeminiProvider::with_key(
        GeminiConfig::new(base_url, MODEL, LIMITS),
        "not-a-real-gemini-key",
    )
    .expect("provider")
}

fn request() -> ProviderRequest {
    ProviderRequest {
        request_id: "request:r1".to_string(),
        provider_id: "gemini:".to_string() + MODEL,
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
    provider: &Arc<GeminiProvider>,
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

/// The exact body a request would use, without a socket.
fn body_for(provider: &GeminiProvider, request: &ProviderRequest) -> serde_json::Value {
    pet_providers::gemini::request_body_for_test(provider, request).expect("the request encodes")
}

fn body_error(provider: &GeminiProvider, request: &ProviderRequest) -> String {
    pet_providers::gemini::request_body_for_test(provider, request)
        .expect_err("the request cannot be encoded")
}

// ---------------------------------------------------------------------------
// Recorded stream shapes (the GenerateContent wire)
// ---------------------------------------------------------------------------

fn chunk(body: &str) -> String {
    format!("data: {body}\n\n")
}

/// A text answer spread over two chunks; the second one states why it stopped.
fn text_stream() -> String {
    [
        chunk(
            r#"{"candidates":[{"content":{"parts":[{"text":"the answer "}],"role":"model"},"index":0}],"usageMetadata":{"promptTokenCount":11,"candidatesTokenCount":2,"totalTokenCount":13},"modelVersion":"gemini-3.0"}"#,
        ),
        chunk(
            r#"{"candidates":[{"content":{"parts":[{"text":"is 4711"}],"role":"model"},"finishReason":"STOP","index":0}],"usageMetadata":{"promptTokenCount":11,"candidatesTokenCount":4,"totalTokenCount":15},"modelVersion":"gemini-3.0"}"#,
        ),
    ]
    .concat()
}

/// The same answer, with the prompt-cache facts the endpoint may report.
fn text_stream_with_cache() -> String {
    [
        chunk(
            r#"{"candidates":[{"content":{"parts":[{"text":"ok"}],"role":"model"},"index":0}],"usageMetadata":{"promptTokenCount":120,"candidatesTokenCount":20,"cachedContentTokenCount":100,"thoughtsTokenCount":5,"totalTokenCount":145}}"#,
        ),
        chunk(
            r#"{"candidates":[{"content":{"parts":[],"role":"model"},"finishReason":"STOP","index":0}]}"#,
        ),
    ]
    .concat()
}

/// A function call. GenerateContent sends the whole `args` object in one part, and the
/// response still says `finishReason: "STOP"`.
fn function_call_stream() -> String {
    chunk(
        r#"{"candidates":[{"content":{"parts":[{"text":"reading it"},{"functionCall":{"name":"fs_read","args":{"path":"notes.txt"}}}],"role":"model"},"finishReason":"STOP","index":0}],"usageMetadata":{"promptTokenCount":30,"candidatesTokenCount":9,"totalTokenCount":39}}"#,
    )
}

fn finish_stream_str(reason: &str) -> &'static str {
    Box::leak(
        chunk(&format!(
            r#"{{"candidates":[{{"content":{{"parts":[{{"text":"partial"}}],"role":"model"}},"finishReason":"{reason}","index":0}}],"usageMetadata":{{"promptTokenCount":10,"candidatesTokenCount":3,"totalTokenCount":13}}}}"#
        ))
        .into_boxed_str(),
    )
}

// ---------------------------------------------------------------------------
// Decoding: a text answer
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_text_stream_completes_with_its_usage_and_its_finish_reason() {
    let endpoint = Endpoint::start(Reply::Sse(finish_stream_str("STOP"))).await;
    let (outcome, sink) = run(&endpoint.provider(), request()).await;
    let outcome = outcome.expect("the answer completes");
    assert_eq!(outcome.finish_reason, FinishReason::Stop);
    assert_eq!(outcome.text, "partial");
    assert_eq!(outcome.usage.input_tokens, 10);
    assert_eq!(outcome.usage.output_tokens, 3);
    assert_eq!(outcome.attempts, 1);
    assert_eq!(sink.text, "partial");
}

#[tokio::test]
async fn a_two_chunk_answer_is_joined_in_arrival_order() {
    let endpoint = Endpoint::start(Reply::Sse(Box::leak(text_stream().into_boxed_str()))).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let outcome = outcome.expect("the answer completes");
    assert_eq!(outcome.text, "the answer is 4711");
    // The last chunk's usage wins: it is the whole request's, and an earlier number is
    // a running total, not a second measurement to add.
    assert_eq!(outcome.usage.input_tokens, 11);
    assert_eq!(outcome.usage.output_tokens, 4);
}

#[tokio::test]
async fn the_reported_prompt_count_is_the_whole_prompt_and_the_cached_part_is_a_subset_of_it() {
    // The opposite of the Messages protocol: `promptTokenCount` already includes the
    // cached tokens (`cachedContentTokenCount` is reported beside it). Summing the two
    // here would claim a prompt 100 tokens longer than the one that was sent, and every
    // later hit rate would be divided by that number.
    let endpoint = Endpoint::start(Reply::Sse(Box::leak(
        text_stream_with_cache().into_boxed_str(),
    )))
    .await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let usage = outcome.expect("the answer completes").usage;
    assert_eq!(usage.input_tokens, 120, "the whole prompt, not 120 + 100");
    assert_eq!(usage.cached_input_tokens, Some(100));
    assert_eq!(usage.output_tokens, 25, "20 generated + 5 of thoughts");
    assert_eq!(usage.reasoning_tokens, Some(5));
    assert_eq!(
        usage.input_tokens + usage.output_tokens,
        145,
        "the endpoint's own total is the sum of the two halves, which is what proves the \
         fold did not double count"
    );
    assert_eq!(usage.source, UsageSource::ProviderStreamFinal);
}

#[tokio::test]
async fn a_stream_that_never_reports_usage_is_missing_rather_than_zero() {
    let endpoint = Endpoint::start(Reply::Sse(
        "data: {\"candidates\":[{\"content\":{\"parts\":[{\"text\":\"hi\"}],\"role\":\"model\"},\"finishReason\":\"STOP\",\"index\":0}]}\n\n",
    ))
    .await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let usage = outcome.expect("the answer completes").usage;
    assert_eq!(usage.source, UsageSource::ProviderMissing);
    assert_eq!(usage.measured_total(), None);
    assert_eq!(
        usage.missing.as_ref().expect("a reason").reason,
        pet_kernel::ports::USAGE_MISSING_PROVIDER_DID_NOT_REPORT
    );
}

#[tokio::test]
async fn a_body_that_ends_before_a_finish_reason_is_a_transport_failure() {
    // GenerateContent has no terminator event: `finishReason` is the only statement that
    // the answer is over. A body that simply ends cannot prove its parts were complete.
    let endpoint = Endpoint::start(Reply::Sse(
        "data: {\"candidates\":[{\"content\":{\"parts\":[{\"text\":\"half an ans\"}],\"role\":\"model\"},\"index\":0}]}\n\n",
    ))
    .await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a truncated answer is not an answer");
    assert_eq!(error.class, ProviderErrorClass::Transport);
    assert_eq!(error.stage, Some(ProviderErrorStage::Stream));
}

#[tokio::test]
async fn a_data_line_that_is_not_json_poisons_the_response() {
    let endpoint = Endpoint::start(Reply::Sse(
        "data: {not json\n\ndata: {\"candidates\":[],\"usageMetadata\":{\"promptTokenCount\":1}}\n\n",
    ))
    .await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("an unreadable frame is not an empty answer");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(error.message.contains("JSON"), "{}", error.message);
}

#[tokio::test]
async fn an_error_object_inside_a_200_is_a_refusal_not_an_empty_answer() {
    let endpoint = Endpoint::start(Reply::Sse(
        "data: {\"error\":{\"code\":400,\"message\":\"API key not valid\",\"status\":\"INVALID_ARGUMENT\"}}\n\n",
    ))
    .await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("the endpoint said it refused");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(
        error.message.contains("API key not valid"),
        "{}",
        error.message
    );
}

#[tokio::test]
async fn a_part_kind_this_adapter_cannot_represent_is_refused_rather_than_dropped() {
    let endpoint = Endpoint::start(Reply::Sse(
        "data: {\"candidates\":[{\"content\":{\"parts\":[{\"inlineData\":{\"mimeType\":\"image/png\",\"data\":\"AAAA\"}}],\"role\":\"model\"},\"finishReason\":\"STOP\",\"index\":0}]}\n\n",
    ))
    .await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a part nobody can read may carry content");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(error.message.contains("inlineData"), "{}", error.message);
}

#[tokio::test]
async fn thought_parts_are_kept_apart_from_the_answer() {
    let endpoint = Endpoint::start(Reply::Sse(
        "data: {\"candidates\":[{\"content\":{\"parts\":[{\"text\":\"let me think\",\"thought\":true},{\"text\":\"the answer\"}],\"role\":\"model\"},\"finishReason\":\"STOP\",\"index\":0}]}\n\n",
    ))
    .await;
    let (outcome, sink) = run(&endpoint.provider(), request()).await;
    let outcome = outcome.expect("the answer completes");
    assert_eq!(outcome.text, "the answer");
    assert_eq!(outcome.reasoning, "let me think");
    assert_eq!(sink.text, "the answer");
    assert_eq!(sink.reasoning, "let me think");
}

// ---------------------------------------------------------------------------
// Decoding: tool calls
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_function_call_is_a_tool_use_even_though_the_finish_reason_says_stop() {
    // The protocol's own fact: a response carrying functionCall still says
    // `finishReason: "STOP"`. Reading the stop alone would end the turn with no tool run.
    let endpoint = Endpoint::start(Reply::Sse(Box::leak(
        function_call_stream().into_boxed_str(),
    )))
    .await;
    let mut request = request();
    // The tool is declared, so the wire name maps back to the contract name: a call to a
    // name nobody declared is the *other* case, and it has its own test.
    request.tools = vec![ToolDeclaration {
        name: "fs.read".to_string(),
        description: "read a file".to_string(),
        parameters: serde_json::json!({"type": "object"}),
    }];
    let (outcome, sink) = run(&endpoint.provider(), request).await;
    let outcome = outcome.expect("the answer completes");
    assert_eq!(outcome.finish_reason, FinishReason::ToolUse);
    assert_eq!(outcome.tool_calls.len(), 1);
    assert_eq!(outcome.tool_calls[0].tool_name, "fs.read");
    assert_eq!(outcome.tool_calls[0].arguments["path"], "notes.txt");
    assert_eq!(sink.tool_calls.len(), 1);
    assert_eq!(outcome.text, "reading it");
}

#[tokio::test]
async fn a_function_call_to_a_name_nobody_declared_carries_the_undeclared_prefix() {
    let endpoint = Endpoint::start(Reply::Sse(
        "data: {\"candidates\":[{\"content\":{\"parts\":[{\"functionCall\":{\"name\":\"made_up_tool\",\"args\":{}}}],\"role\":\"model\"},\"finishReason\":\"STOP\",\"index\":0}]}\n\n",
    ))
    .await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let outcome = outcome.expect("the answer completes");
    assert_eq!(outcome.tool_calls[0].tool_name, "undeclared.made_up_tool");
}

#[tokio::test]
async fn arguments_that_are_not_an_object_are_a_malformed_call() {
    let endpoint = Endpoint::start(Reply::Sse(
        "data: {\"candidates\":[{\"content\":{\"parts\":[{\"functionCall\":{\"name\":\"fs_read\",\"args\":\"a string\"}}],\"role\":\"model\"},\"finishReason\":\"STOP\",\"index\":0}]}\n\n",
    ))
    .await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a call whose arguments are not an object cannot run");
    assert_eq!(error.class, ProviderErrorClass::MalformedToolCall);
    assert!(error.message.contains("fs_read"), "{}", error.message);
}

#[tokio::test]
async fn a_function_call_without_a_name_is_a_protocol_failure() {
    let endpoint = Endpoint::start(Reply::Sse(
        "data: {\"candidates\":[{\"content\":{\"parts\":[{\"functionCall\":{\"args\":{\"a\":1}}}],\"role\":\"model\"},\"finishReason\":\"STOP\",\"index\":0}]}\n\n",
    ))
    .await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a nameless call cannot be paired with any result");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
}

// ---------------------------------------------------------------------------
// Decoding: stop reasons
// ---------------------------------------------------------------------------

#[tokio::test]
async fn max_tokens_is_a_length_stop_with_the_text_it_did_produce() {
    let endpoint = Endpoint::start(Reply::Sse(finish_stream_str("MAX_TOKENS"))).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let outcome = outcome.expect("a truncated answer is still an answer");
    assert_eq!(outcome.finish_reason, FinishReason::Length);
    assert_eq!(outcome.text, "partial");
}

#[tokio::test]
async fn the_safety_family_is_a_content_filter_not_a_generic_error() {
    for reason in [
        "SAFETY",
        "PROHIBITED_CONTENT",
        "BLOCKLIST",
        "SPII",
        "RECITATION",
    ] {
        let endpoint = Endpoint::start(Reply::Sse(finish_stream_str(reason))).await;
        let (outcome, _) = run(&endpoint.provider(), request()).await;
        let outcome = outcome.unwrap_or_else(|error| panic!("{reason}: {error:?}"));
        assert_eq!(
            outcome.finish_reason,
            FinishReason::ContentFilter,
            "{reason}"
        );
    }
}

#[tokio::test]
async fn a_blocked_prompt_is_a_content_filter_stop_not_an_empty_answer() {
    let endpoint = Endpoint::start(Reply::Sse(
        "data: {\"promptFeedback\":{\"blockReason\":\"SAFETY\"}}\n\n",
    ))
    .await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let outcome = outcome.expect("the endpoint pronounced on the prompt");
    assert_eq!(outcome.finish_reason, FinishReason::ContentFilter);
    assert_eq!(outcome.text, "");
}

#[tokio::test]
async fn a_malformed_function_call_stop_is_its_own_class() {
    let endpoint = Endpoint::start(Reply::Sse(finish_stream_str("MALFORMED_FUNCTION_CALL"))).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("the model's own call was unreadable");
    assert_eq!(error.class, ProviderErrorClass::MalformedToolCall);
}

#[tokio::test]
async fn an_unspecified_finish_reason_is_not_yet_a_finish() {
    // Streaming sends several chunks; `FINISH_REASON_UNSPECIFIED` is what a chunk that
    // states nothing looks like when it states it explicitly. Treating it as "finished"
    // would end an answer on its first chunk.
    let endpoint = Endpoint::start(Reply::Sse(Box::leak(
        [
            chunk(
                r#"{"candidates":[{"content":{"parts":[{"text":"one "}],"role":"model"},"finishReason":"FINISH_REASON_UNSPECIFIED","index":0}],"usageMetadata":{"promptTokenCount":5,"candidatesTokenCount":1,"totalTokenCount":6}}"#,
            ),
            chunk(
                r#"{"candidates":[{"content":{"parts":[{"text":"two"}],"role":"model"},"finishReason":"STOP","index":0}],"usageMetadata":{"promptTokenCount":5,"candidatesTokenCount":2,"totalTokenCount":7}}"#,
            ),
        ]
        .concat()
        .into_boxed_str(),
    )))
    .await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let outcome = outcome.expect("the answer completes");
    assert_eq!(outcome.text, "one two");
    assert_eq!(outcome.finish_reason, FinishReason::Stop);
}

#[tokio::test]
async fn a_finish_reason_this_adapter_does_not_know_is_a_protocol_failure() {
    let endpoint = Endpoint::start(Reply::Sse(finish_stream_str("SOMETHING_NEW"))).await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("an unknown stop reason may mean content is missing");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
    assert!(error.message.contains("SOMETHING_NEW"), "{}", error.message);
}

// ---------------------------------------------------------------------------
// The non-streaming path (`:generateContent`)
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_declared_streaming_refusal_uses_the_whole_json_answer_instead_of_sse() {
    let whole = r#"{"candidates":[{"content":{"parts":[{"text":"the whole answer"}],"role":"model"},"finishReason":"STOP","index":0}],"usageMetadata":{"promptTokenCount":9,"candidatesTokenCount":4,"totalTokenCount":13}}"#;
    let endpoint = Endpoint::start(Reply::Json(whole)).await;
    let provider = Arc::new(
        GeminiProvider::with_key(
            GeminiConfig::new(&endpoint.api_base(), MODEL, LIMITS)
                .with_streaming(CapabilityState::Unsupported),
            "not-a-real-gemini-key",
        )
        .expect("provider"),
    );
    let (outcome, _) = run(&provider, request()).await;
    let outcome = outcome.expect("a declared non-streaming endpoint is slower, not broken");
    assert_eq!(outcome.text, "the whole answer");
    assert_eq!(outcome.usage.source, UsageSource::ProviderReported);
    assert_eq!(outcome.usage.input_tokens, 9);
    // The method changed, not a flag in the body: GenerateContent has no `stream` field.
    let captured = endpoint.captured();
    assert_eq!(
        captured[0].target,
        format!("/v1beta/models/{MODEL}:generateContent"),
        "a non-streaming turn calls the other method"
    );
    assert!(captured[0].head.contains("accept: application/json\r\n"));
    let bodies = captured[0].json();
    assert!(bodies.get("stream").is_none());
}

#[tokio::test]
async fn a_whole_json_answer_that_is_not_json_names_the_body() {
    let endpoint = Endpoint::start(Reply::Json("not json at all")).await;
    let provider = Arc::new(
        GeminiProvider::with_key(
            GeminiConfig::new(&endpoint.api_base(), MODEL, LIMITS)
                .with_streaming(CapabilityState::Unsupported),
            "not-a-real-gemini-key",
        )
        .expect("provider"),
    );
    let (outcome, _) = run(&provider, request()).await;
    let error = outcome.expect_err("a body that is not JSON is not an answer");
    assert_eq!(error.class, ProviderErrorClass::Protocol);
}

// ---------------------------------------------------------------------------
// The request body
// ---------------------------------------------------------------------------

#[tokio::test]
async fn the_endpoint_is_the_model_scoped_method_and_the_key_is_a_header() {
    let endpoint = Endpoint::start(Reply::Sse(finish_stream_str("STOP"))).await;
    let _ = run(&endpoint.provider(), request()).await;
    let captured = endpoint.captured();
    assert_eq!(
        captured[0].target,
        format!("/v1beta/models/{MODEL}:streamGenerateContent?alt=sse"),
        "the method name is the streaming switch, and `alt=sse` is what makes it a stream"
    );
    assert!(
        captured[0]
            .head
            .contains("x-goog-api-key: not-a-real-gemini-key"),
        "got {}",
        captured[0].head
    );
    // A key in a query string ends up in every access log on the way.
    assert!(
        !captured[0].target.contains("key="),
        "the key never travels in the URL: {}",
        captured[0].target
    );
    assert!(!captured[0].head.contains("authorization"));
}

#[tokio::test]
async fn a_leading_system_turn_becomes_the_system_instruction() {
    let endpoint = Endpoint::start(Reply::Sse(finish_stream_str("STOP"))).await;
    let provider = endpoint.provider();
    let mut request = request();
    request.messages = vec![
        ChatMessage::new(Role::System, "one"),
        ChatMessage::new(Role::System, "two"),
        ChatMessage::new(Role::User, "hi"),
    ];
    let body = body_for(&provider, &request);
    assert_eq!(body["systemInstruction"]["parts"][0]["text"], "one\n\ntwo");
    assert_eq!(
        body["contents"].as_array().expect("contents").len(),
        1,
        "the system turns are not also sent as turns"
    );
}

#[tokio::test]
async fn a_system_turn_in_the_middle_of_the_history_keeps_its_text_and_its_origin() {
    let endpoint = Endpoint::start(Reply::Sse(finish_stream_str("STOP"))).await;
    let provider = endpoint.provider();
    let mut request = request();
    request.messages = vec![
        ChatMessage::new(Role::System, "rules"),
        ChatMessage::new(Role::User, "hi"),
        ChatMessage::new(Role::System, "a note added between turns"),
        ChatMessage::new(Role::User, "again"),
    ];
    let body = body_for(&provider, &request);
    assert_eq!(body["systemInstruction"]["parts"][0]["text"], "rules");
    let contents = body["contents"].as_array().expect("contents");
    let text = contents
        .iter()
        .flat_map(|turn| turn["parts"].as_array().cloned().unwrap_or_default())
        .filter_map(|part| part["text"].as_str().map(str::to_string))
        .collect::<Vec<_>>()
        .join("|");
    assert!(
        text.contains("a note added between turns"),
        "the note must not be dropped: {text}"
    );
    assert!(
        text.contains("background note"),
        "and it must still say where it came from: {text}"
    );
}

#[tokio::test]
async fn an_image_travels_as_inline_data_with_its_own_mime() {
    let endpoint = Endpoint::start(Reply::Sse(finish_stream_str("STOP"))).await;
    let provider = endpoint.provider();
    let mut request = request();
    request.messages = vec![
        ChatMessage::new(Role::User, "look").with_images(vec![ImagePart {
            mime: "image/png".to_string(),
            sha256: "0".repeat(64),
            source: "a.png".to_string(),
            bytes: 4,
            data_base64: "AAAA".to_string(),
        }]),
    ];
    let body = body_for(&provider, &request);
    let parts = body["contents"][0]["parts"].as_array().expect("parts");
    let image = parts
        .iter()
        .find(|part| part.get("inlineData").is_some())
        .expect("the picture travels");
    assert_eq!(image["inlineData"]["mimeType"], "image/png");
    assert_eq!(image["inlineData"]["data"], "AAAA");
}

#[tokio::test]
async fn tools_travel_as_function_declarations_with_their_schema() {
    let endpoint = Endpoint::start(Reply::Sse(finish_stream_str("STOP"))).await;
    let provider = endpoint.provider();
    let mut request = request();
    request.tools = vec![ToolDeclaration {
        name: "fs.read".to_string(),
        description: "read a file".to_string(),
        parameters: serde_json::json!({"type": "object", "properties": {"path": {"type": "string"}}}),
    }];
    let body = body_for(&provider, &request);
    let declarations = body["tools"][0]["functionDeclarations"]
        .as_array()
        .expect("functionDeclarations");
    assert_eq!(declarations.len(), 1);
    assert_eq!(declarations[0]["name"], "fs_read");
    assert_eq!(declarations[0]["description"], "read a file");
    assert_eq!(
        declarations[0]["parameters"]["properties"]["path"]["type"],
        "string"
    );
}

#[tokio::test]
async fn a_tool_round_trip_repeats_the_declared_name_on_both_turns() {
    // The pairing on this wire is the *name*, not an id: a `functionResponse` that names
    // anything else answers nothing.
    let endpoint = Endpoint::start(Reply::Sse(finish_stream_str("STOP"))).await;
    let provider = endpoint.provider();
    let mut request = request();
    request.tools = vec![ToolDeclaration {
        name: "fs.read".to_string(),
        description: "read a file".to_string(),
        parameters: serde_json::json!({"type": "object"}),
    }];
    request.messages = vec![
        ChatMessage::new(Role::User, "read notes.txt"),
        ChatMessage::new(Role::Assistant, "").with_tool_calls(vec![WireToolCall {
            id: "op:1".to_string(),
            name: "fs.read".to_string(),
            arguments: r#"{"path":"notes.txt"}"#.to_string(),
        }]),
        ChatMessage::new(Role::Tool, "the answer is 4711-wren").answering("op:1"),
    ];
    let body = body_for(&provider, &request);
    let contents = body["contents"].as_array().expect("contents");
    let call = contents
        .iter()
        .flat_map(|turn| turn["parts"].as_array().cloned().unwrap_or_default())
        .find(|part| part.get("functionCall").is_some())
        .expect("the call is replayed");
    assert_eq!(call["functionCall"]["name"], "fs_read");
    assert_eq!(call["functionCall"]["args"]["path"], "notes.txt");
    let result = contents
        .iter()
        .flat_map(|turn| turn["parts"].as_array().cloned().unwrap_or_default())
        .find(|part| part.get("functionResponse").is_some())
        .expect("the result is replayed");
    assert_eq!(
        result["functionResponse"]["name"], "fs_read",
        "the response must name the function it answers"
    );
    assert_eq!(
        result["functionResponse"]["response"]["result"],
        "the answer is 4711-wren"
    );
    // The role of a tool answer is `user`: there is no `tool` role on this wire.
    let tool_turn = contents
        .iter()
        .find(|turn| turn["parts"].to_string().contains("functionResponse"))
        .expect("the turn carrying the result");
    assert_eq!(tool_turn["role"], "user");
}

#[tokio::test]
async fn a_tool_result_whose_call_is_not_in_this_history_is_refused_by_id() {
    let endpoint = Endpoint::start(Reply::Sse(finish_stream_str("STOP"))).await;
    let provider = endpoint.provider();
    let mut request = request();
    request.messages = vec![
        ChatMessage::new(Role::User, "hi"),
        ChatMessage::new(Role::Tool, "orphan").answering("op:unknown"),
    ];
    let reason = body_error(&provider, &request);
    assert!(reason.contains("op:unknown"), "{reason}");
}

#[tokio::test]
async fn a_history_that_starts_with_the_model_is_refused_with_a_reason() {
    let endpoint = Endpoint::start(Reply::Sse(finish_stream_str("STOP"))).await;
    let provider = endpoint.provider();
    let mut request = request();
    request.messages = vec![ChatMessage::new(Role::Assistant, "I spoke first")];
    let reason = body_error(&provider, &request);
    assert!(reason.contains("first turn"), "{reason}");
}

#[tokio::test]
async fn stored_arguments_that_are_not_an_object_are_refused_by_name() {
    let endpoint = Endpoint::start(Reply::Sse(finish_stream_str("STOP"))).await;
    let provider = endpoint.provider();
    let mut request = request();
    request.messages = vec![
        ChatMessage::new(Role::User, "hi"),
        ChatMessage::new(Role::Assistant, "").with_tool_calls(vec![WireToolCall {
            id: "op:1".to_string(),
            name: "fs.read".to_string(),
            arguments: "[\"not\",\"an\",\"object\"]".to_string(),
        }]),
    ];
    let reason = body_error(&provider, &request);
    assert!(reason.contains("fs.read"), "{reason}");
}

#[tokio::test]
async fn an_assistant_turn_carrying_an_image_is_refused_rather_than_stripped() {
    let endpoint = Endpoint::start(Reply::Sse(finish_stream_str("STOP"))).await;
    let provider = endpoint.provider();
    let mut request = request();
    request.messages = vec![
        ChatMessage::new(Role::User, "hi"),
        ChatMessage::new(Role::Assistant, "look").with_images(vec![ImagePart {
            mime: "image/png".to_string(),
            sha256: "0".repeat(64),
            source: "a.png".to_string(),
            bytes: 4,
            data_base64: "AAAA".to_string(),
        }]),
    ];
    let reason = body_error(&provider, &request);
    assert!(reason.contains("image"), "{reason}");
}

#[tokio::test]
async fn a_message_without_media_keeps_the_plain_text_part() {
    let endpoint = Endpoint::start(Reply::Sse(finish_stream_str("STOP"))).await;
    let provider = endpoint.provider();
    let body = body_for(&provider, &request());
    let parts = body["contents"][0]["parts"].as_array().expect("parts");
    assert_eq!(parts.len(), 1);
    assert_eq!(parts[0]["text"], "hi");
}

#[tokio::test]
async fn the_request_states_the_output_ceiling_from_the_call() {
    let endpoint = Endpoint::start(Reply::Sse(finish_stream_str("STOP"))).await;
    let provider = endpoint.provider();
    let mut request = request();
    request.max_tokens = 1_234;
    let body = body_for(&provider, &request);
    assert_eq!(body["generationConfig"]["maxOutputTokens"], 1_234);
}

// ---------------------------------------------------------------------------
// Capabilities are declarations
// ---------------------------------------------------------------------------

#[tokio::test]
async fn the_thinking_dialect_is_one_fact_with_one_wire_spelling() {
    let endpoint = Endpoint::start(Reply::Sse(finish_stream_str("STOP"))).await;
    let mut request = request();
    request.reasoning_enabled = false;

    let unspecified = provider_for(&endpoint.api_base());
    assert_eq!(
        unspecified.reasoning_downgrade_support(),
        CapabilityState::Unknown
    );
    assert!(body_for(&unspecified, &request)
        .get("generationConfig")
        .and_then(|config| config.get("thinkingConfig"))
        .is_none());

    let spelled = GeminiProvider::with_key(
        GeminiConfig::new(&endpoint.api_base(), MODEL, LIMITS)
            .with_thinking(GeminiThinking::BudgetZeroSpelled),
        "not-a-real-gemini-key",
    )
    .expect("provider");
    assert_eq!(
        spelled.reasoning_downgrade_support(),
        CapabilityState::Supported
    );
    assert_eq!(
        body_for(&spelled, &request)["generationConfig"]["thinkingConfig"]["thinkingBudget"],
        0
    );

    let refused = GeminiProvider::with_key(
        GeminiConfig::new(&endpoint.api_base(), MODEL, LIMITS)
            .with_thinking(GeminiThinking::Unsupported),
        "not-a-real-gemini-key",
    )
    .expect("provider");
    assert_eq!(
        refused.reasoning_downgrade_support(),
        CapabilityState::Unsupported
    );
    assert!(body_for(&refused, &request)
        .get("generationConfig")
        .and_then(|config| config.get("thinkingConfig"))
        .is_none());
}

#[tokio::test]
async fn a_request_that_wants_thinking_carries_no_thinking_config() {
    // Asking for thoughts would make every tool continuation depend on the `thoughtSignature`
    // coming back: the adapter records and replays what it *receives* (see
    // `tests/opaque_signature_replay.rs`), but it never opens that channel itself.
    let endpoint = Endpoint::start(Reply::Sse(finish_stream_str("STOP"))).await;
    let body = body_for(&endpoint.provider(), &request());
    assert!(body
        .get("generationConfig")
        .and_then(|config| config.get("thinkingConfig"))
        .is_none());
}

#[tokio::test]
async fn a_declared_tool_refusal_keeps_the_tools_off_the_wire() {
    let endpoint = Endpoint::start(Reply::Sse(finish_stream_str("STOP"))).await;
    let provider = Arc::new(
        GeminiProvider::with_key(
            GeminiConfig::new(&endpoint.api_base(), MODEL, LIMITS)
                .with_tools(CapabilityState::Unsupported),
            "not-a-real-gemini-key",
        )
        .expect("provider"),
    );
    let mut request = request();
    request.tools = vec![ToolDeclaration {
        name: "fs.read".to_string(),
        description: "read".to_string(),
        parameters: serde_json::json!({"type": "object"}),
    }];
    assert!(body_for(&provider, &request).get("tools").is_none());
}

#[tokio::test]
async fn a_declared_image_refusal_refuses_the_request_instead_of_dropping_the_picture() {
    let endpoint = Endpoint::start(Reply::Sse(finish_stream_str("STOP"))).await;
    let provider = Arc::new(
        GeminiProvider::with_key(
            GeminiConfig::new(&endpoint.api_base(), MODEL, LIMITS)
                .with_images(CapabilityState::Unsupported),
            "not-a-real-gemini-key",
        )
        .expect("provider"),
    );
    let mut request = request();
    request.messages = vec![
        ChatMessage::new(Role::User, "look").with_images(vec![ImagePart {
            mime: "image/png".to_string(),
            sha256: "0".repeat(64),
            source: "a.png".to_string(),
            bytes: 4,
            data_base64: "AAAA".to_string(),
        }]),
    ];
    let (outcome, _) = run(&provider, request).await;
    let error = outcome.expect_err("the picture was declined, not silently dropped");
    assert!(error.message.contains("image"), "{}", error.message);
    assert_eq!(endpoint.request_count(), 0, "nothing was sent");
}

#[tokio::test]
async fn capabilities_are_declared_by_the_caller_never_read_from_the_model_id() {
    // The model id says "gemini"; the declarations say "no tools, no pictures, no stream".
    // If anything in the adapter read the id, the wire would disagree with the declaration.
    let endpoint = Endpoint::start(Reply::Json(
        r#"{"candidates":[{"content":{"parts":[{"text":"ok"}],"role":"model"},"finishReason":"STOP","index":0}]}"#,
    ))
    .await;
    let provider = GeminiProvider::with_key(
        GeminiConfig::new(&endpoint.api_base(), "gemini-3.0-flash-thinking", LIMITS)
            .with_tools(CapabilityState::Unsupported)
            .with_images(CapabilityState::Unsupported)
            .with_streaming(CapabilityState::Unsupported),
        "not-a-real-gemini-key",
    )
    .expect("provider");
    let mut request = request();
    request.model_id = "gemini-3.0-flash-thinking".to_string();
    request.tools = vec![ToolDeclaration {
        name: "fs.read".to_string(),
        description: "read".to_string(),
        parameters: serde_json::json!({"type": "object"}),
    }];
    let body = body_for(&provider, &request);
    assert!(body.get("tools").is_none(), "the declaration decides");
    assert!(body["generationConfig"].get("thinkingConfig").is_none());
    // A static guard on the production half: no branch may look at the model id.
    let source = include_str!("../src/gemini.rs");
    let production = source
        .split("#[cfg(test)]")
        .next()
        .expect("the module body");
    for forbidden in [
        "model_id.starts_with",
        "model_id.contains",
        "model_id.split",
        "model_id.to_lowercase",
        "starts_with(\"gemini",
        "contains(\"gemini",
        ".starts_with(\"claude",
    ] {
        assert!(
            !production.contains(forbidden),
            "a capability must not be read from a model name: found {forbidden}"
        );
    }
}

#[tokio::test]
async fn every_error_leaves_through_the_redacting_constructor() {
    let source = include_str!("../src/gemini.rs");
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

#[tokio::test]
async fn the_debug_output_never_contains_the_key() {
    let endpoint = Endpoint::start(Reply::Sse(finish_stream_str("STOP"))).await;
    let provider = endpoint.provider();
    let text = format!("{provider:?}");
    assert!(!text.contains("not-a-real-gemini-key"));
}

// ---------------------------------------------------------------------------
// The caller's bounds, and the shared retry classes
// ---------------------------------------------------------------------------

#[cfg(feature = "retry")]
#[tokio::test]
async fn a_rate_limited_endpoint_is_retried_within_the_attempt_budget() {
    let endpoint = Endpoint::script(vec![
        Reply::Status(429, r#"{"error":{"code":429,"message":"slow down"}}"#),
        Reply::Sse(finish_stream_str("STOP")),
    ])
    .await;
    let mut request = request();
    request.attempts_remaining = 3;
    let (outcome, _) = run(&endpoint.provider(), request).await;
    let outcome = outcome.expect("the second attempt answers");
    assert_eq!(outcome.attempts, 2);
    assert_eq!(endpoint.request_count(), 2);
    assert_eq!(outcome.text, "partial");
}

#[tokio::test]
async fn a_rejected_request_is_not_asked_again() {
    let endpoint = Endpoint::start(Reply::Status(
        400,
        r#"{"error":{"code":400,"message":"bad request"}}"#,
    ))
    .await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a verdict is not retried");
    assert_eq!(error.class, ProviderErrorClass::RequestRejected);
    assert_eq!(endpoint.request_count(), 1);
    assert!(error.message.contains("bad request"), "{}", error.message);
}

#[cfg(feature = "retry")]
#[tokio::test]
async fn the_caller_s_attempt_budget_caps_the_requests_the_adapter_makes() {
    let endpoint = Endpoint::start(Reply::Status(500, r#"{"error":{"code":500}}"#)).await;
    let mut request = request();
    request.attempts_remaining = 2;
    let (outcome, _) = run(&endpoint.provider(), request).await;
    let error = outcome.expect_err("the endpoint kept failing");
    assert_eq!(error.class, ProviderErrorClass::ServerError);
    assert_eq!(
        endpoint.request_count(),
        2,
        "the caller's ceiling is the bound"
    );
    assert_eq!(error.attempts, 2);
}

#[tokio::test]
async fn the_caller_s_deadline_abandons_the_attempt_and_says_so() {
    let endpoint = Endpoint::start(Reply::Silent(Duration::from_secs(30))).await;
    let mut request = request();
    request.deadline_ms = Some(150);
    let started = Instant::now();
    let (outcome, _) = run(&endpoint.provider(), request).await;
    let error = outcome.expect_err("the caller's clock is the bound");
    assert_eq!(error.stage, Some(ProviderErrorStage::Timeout));
    assert!(
        started.elapsed() < Duration::from_secs(5),
        "the deadline must not wait for the endpoint's own timeout: {:?}",
        started.elapsed()
    );
}

#[tokio::test]
async fn a_cancelled_token_sends_nothing_at_all() {
    let endpoint = Endpoint::start(Reply::Sse(finish_stream_str("STOP"))).await;
    let provider = endpoint.provider();
    let cancel = CancelToken::new();
    cancel.cancel("test", "gemini_wire");
    let mut sink = RecordingSink::default();
    let outcome = provider.stream(request(), &mut sink, cancel).await;
    let error = outcome.expect_err("a cancelled turn sends nothing");
    assert_eq!(error.class, ProviderErrorClass::Cancelled);
    assert_eq!(endpoint.request_count(), 0);
}

#[tokio::test]
async fn an_authentication_failure_is_its_own_class_and_names_the_credential() {
    let endpoint = Endpoint::start(Reply::Status(
        403,
        r#"{"error":{"code":403,"message":"API key not valid. Please pass a valid API key."}}"#,
    ))
    .await;
    let (outcome, _) = run(&endpoint.provider(), request()).await;
    let error = outcome.expect_err("a refused credential is a verdict");
    assert_eq!(error.class, ProviderErrorClass::Auth);
    assert!(
        error.message.to_lowercase().contains("x-goog-api-key")
            || error.message.to_lowercase().contains("api key"),
        "the message says which credential was refused: {}",
        error.message
    );
    assert!(!error.message.contains("not-a-real-gemini-key"));
}
