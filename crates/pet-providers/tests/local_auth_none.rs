//! A connection that authenticates nothing, over a real socket (D4.5 local-auth).
//!
//! `auth.rs` pins the mode itself (the two spellings, the default, the contradiction rules) as
//! pure values. What a unit test cannot show is the fact this change exists for: **no
//! `Authorization` header leaves the process**, on any of the three requests a turn makes —
//! `GET /models`, the streamed chat request, and the request that carries a tool result back —
//! while the `bearer` default keeps sending exactly the header it sent before.
//!
//! So every case here starts a throwaway HTTP server on `127.0.0.1`, records the request head
//! **verbatim** (lowercased, which is all a header check needs) and the body, and asserts on
//! what really arrived. Nothing leaves the loopback interface, and no key from the environment
//! is involved: the key is either handed over explicitly or there is none.
//!
//! The negative half is asserted on the same server in the same test wherever it is cheap — a
//! "header is absent" assertion is worthless if the same code path cannot produce one.

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

use pet_kernel::ports::{
    ChatMessage, ModelLimits, Provider, ProviderRequest, RecordingSink, Role, ToolDeclaration,
    WireToolCall,
};
use pet_kernel::CancelToken;
use pet_providers::openai::{discover_model, OpenAiCompatConfig, OpenAiCompatProvider};
use pet_providers::{AuthMode, Credential};

const MODEL: &str = "local-model";

/// One recorded request: the head as it arrived (lowercased) and the body.
#[derive(Clone, Debug)]
struct Recorded {
    head: String,
    body: String,
}

impl Recorded {
    /// Whether any `Authorization` header arrived at all — the one fact every `none` case turns
    /// on. Matched on the head as a whole so a header folded into another line still counts.
    fn carries_authorization(&self) -> bool {
        self.head.contains("authorization")
    }
}

/// A loopback endpoint that answers `GET /models` with a listing and
/// `POST /chat/completions` with the next scripted SSE payload.
struct Endpoint {
    base_url: String,
    requests: Arc<Mutex<Vec<Recorded>>>,
    seen: Arc<AtomicUsize>,
}

impl Endpoint {
    async fn start(chat_payloads: Vec<String>) -> Endpoint {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("local address");
        let requests = Arc::new(Mutex::new(Vec::new()));
        let seen = Arc::new(AtomicUsize::new(0));
        let recorded = Arc::clone(&requests);
        let counter = Arc::clone(&seen);
        let payloads = Arc::new(Mutex::new(chat_payloads));
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                counter.fetch_add(1, Ordering::SeqCst);
                let recorded = Arc::clone(&recorded);
                let payloads = Arc::clone(&payloads);
                tokio::spawn(async move {
                    let Some((mut stream, request)) = read_request(stream).await else {
                        return;
                    };
                    // `/models` is asked before any chat request, so the path decides the
                    // answer; a chat request takes the next payload once (the last repeats).
                    let listing = request.head.starts_with("get /models")
                        || request.head.contains(" /models ");
                    let payload = if listing {
                        // A listing that declares this model's window and ceiling, which is the
                        // only thing discovery is asked for.
                        String::new()
                    } else {
                        let mut queue = payloads.lock().expect("payload queue");
                        if queue.len() > 1 {
                            queue.remove(0)
                        } else {
                            queue.first().cloned().unwrap_or_default()
                        }
                    };
                    recorded.lock().expect("requests").push(request);
                    let response = if listing {
                        let body = json!({
                            "object": "list",
                            "data": [{
                                "id": MODEL,
                                "object": "model",
                                "context_window": 32768,
                                "maxOutputTokens": 2048,
                            }],
                        })
                        .to_string();
                        format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n\
Content-Length: {}\r\nConnection: close\r\n\r\n{body}",
                            body.len()
                        )
                    } else {
                        format!(
                            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\
Content-Length: {}\r\nConnection: close\r\n\r\n{payload}",
                            payload.len()
                        )
                    };
                    let _ = stream.write_all(response.as_bytes()).await;
                    let _ = stream.flush().await;
                    let _ = stream.shutdown().await;
                });
            }
        });
        Endpoint {
            base_url: format!("http://{address}"),
            requests,
            seen,
        }
    }

    fn recorded(&self) -> Vec<Recorded> {
        self.requests.lock().expect("requests").clone()
    }

    fn requests(&self) -> usize {
        self.seen.load(Ordering::SeqCst)
    }

    fn config(&self, auth_mode: AuthMode) -> OpenAiCompatConfig {
        OpenAiCompatConfig::new(
            &self.base_url,
            MODEL,
            ModelLimits::declared(32_768, 2_048).expect("declared limits"),
        )
        .with_auth_mode(auth_mode)
    }

    /// The local-engine provider: no key at all, and no credential header on anything it sends.
    fn provider_without_key(&self) -> OpenAiCompatProvider {
        OpenAiCompatProvider::without_key(self.config(AuthMode::None))
            .expect("a none connection builds without a key")
    }

    /// The unchanged default: a key travels as a bearer token.
    fn provider_with_key(&self) -> OpenAiCompatProvider {
        OpenAiCompatProvider::with_key(self.config(AuthMode::Bearer), "sk-local-test-key")
            .expect("a bearer connection builds from its key")
    }
}

/// One SSE payload that answers with text and terminates.
fn text_stream(text: &str) -> String {
    format!(
        "data: {}\n\ndata: {}\n\ndata: [DONE]\n\n",
        json!({"id": "chatcmpl-1", "object": "chat.completion.chunk",
               "choices": [{"index": 0, "delta": {"role": "assistant", "content": text},
                            "finish_reason": null}]}),
        json!({"id": "chatcmpl-1", "object": "chat.completion.chunk",
               "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
               "usage": {"prompt_tokens": 9, "completion_tokens": 3, "total_tokens": 12}}),
    )
}

/// One SSE payload that asks for a tool call, in two argument fragments — the shape a real
/// endpoint streams, so the tool round trip under test is a real one.
fn tool_call_stream() -> String {
    format!(
        "data: {}\n\ndata: {}\n\ndata: {}\n\ndata: [DONE]\n\n",
        json!({"choices": [{"index": 0, "delta": {"tool_calls": [{
            "index": 0, "id": "call_1",
            "function": {"name": "fs_read", "arguments": "{\"path\":"}}]}}]}),
        json!({"choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0,
            "function": {"arguments": "\"notes.txt\"}"}}]}}]}),
        json!({"choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]}),
    )
}

async fn read_request(mut stream: TcpStream) -> Option<(TcpStream, Recorded)> {
    let mut buffer = Vec::new();
    let mut chunk = [0u8; 8_192];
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
    Some((
        stream,
        Recorded {
            head,
            body: String::from_utf8_lossy(&buffer[head_end..]).to_string(),
        },
    ))
}

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack
        .windows(needle.len())
        .position(|window| window == needle)
}

fn request(messages: Vec<ChatMessage>, tools: Vec<ToolDeclaration>) -> ProviderRequest {
    ProviderRequest {
        request_id: "request:local-auth".to_string(),
        provider_id: "openai-compatible:local-model".to_string(),
        model_id: MODEL.to_string(),
        messages,
        tools,
        max_tokens: 256,
        reasoning_enabled: false,
        attempts_remaining: u32::MAX,
        deadline_ms: None,
    }
}

async fn stream_once(
    provider: &dyn Provider,
    request: ProviderRequest,
) -> (pet_kernel::ports::ProviderOutcome, RecordingSink) {
    let mut sink = RecordingSink::default();
    let outcome = provider
        .stream(request, &mut sink, CancelToken::new())
        .await
        .expect("the loopback endpoint answers");
    (outcome, sink)
}

#[tokio::test]
async fn a_none_connection_streams_with_no_authorization_header() {
    let endpoint = Endpoint::start(vec![text_stream("hi from the local engine")]).await;
    let provider = endpoint.provider_without_key();
    let (outcome, _sink) = stream_once(
        &provider,
        request(vec![ChatMessage::new(Role::User, "hi")], Vec::new()),
    )
    .await;
    assert_eq!(outcome.text, "hi from the local engine");
    assert_eq!(endpoint.requests(), 1);

    let recorded = endpoint.recorded();
    assert_eq!(recorded.len(), 1);
    assert!(
        !recorded[0].carries_authorization(),
        "a `none` connection must not send a credential header:\n{}",
        recorded[0].head
    );
    // The request is otherwise a normal Chat Completions request: the mode removes a header and
    // nothing else.
    assert!(
        recorded[0].head.starts_with("post /chat/completions"),
        "{}",
        recorded[0].head
    );
    assert!(
        recorded[0].body.contains("\"model\":\"local-model\""),
        "{}",
        recorded[0].body
    );
}

#[tokio::test]
async fn the_bearer_default_still_sends_its_header() {
    // The control for every "absent" assertion in this file: the same server, the same request,
    // one different mode. If this ever stops carrying a header, the `none` cases prove nothing.
    let endpoint = Endpoint::start(vec![text_stream("keyed answer")]).await;
    let provider = endpoint.provider_with_key();
    let (outcome, _sink) = stream_once(
        &provider,
        request(vec![ChatMessage::new(Role::User, "hi")], Vec::new()),
    )
    .await;
    assert_eq!(outcome.text, "keyed answer");

    let recorded = endpoint.recorded();
    assert_eq!(recorded.len(), 1);
    assert!(
        recorded[0]
            .head
            .contains("authorization: bearer sk-local-test-key"),
        "the default mode sends exactly the header it always sent:\n{}",
        recorded[0].head
    );
}

#[tokio::test]
async fn a_none_connection_asks_the_model_listing_with_no_authorization_header() {
    let endpoint = Endpoint::start(vec![text_stream("unused")]).await;
    let (declared, _capabilities) =
        discover_model(&endpoint.base_url, MODEL, Credential::none(), 5_000).await;
    let limits = declared
        .resolved(pet_providers::LimitSource::ProviderMetadata)
        .expect("the listing declares a window")
        .limits;
    assert_eq!(limits.context_window, 32_768);
    assert_eq!(limits.max_output_tokens, 2_048);

    let recorded = endpoint.recorded();
    assert_eq!(recorded.len(), 1);
    assert!(
        recorded[0].head.starts_with("get /models"),
        "{}",
        recorded[0].head
    );
    assert!(
        !recorded[0].carries_authorization(),
        "the listing authenticates exactly as the streamed request does — and this connection \
         authenticates nothing:\n{}",
        recorded[0].head
    );
}

#[tokio::test]
async fn a_tool_round_trip_carries_no_authorization_header_on_either_request() {
    // Two requests make one tool round trip: the model asks for a call, and the request that
    // carries the tool's answer back is a second request. The mode has to hold for both — a
    // header that reappears on the follow-up is the same key reaching the same endpoint.
    let endpoint = Endpoint::start(vec![
        tool_call_stream(),
        text_stream("the file says one line"),
    ])
    .await;
    let provider = endpoint.provider_without_key();
    let tool = ToolDeclaration {
        name: "fs.read".to_string(),
        description: "read a file".to_string(),
        parameters: json!({
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        }),
    };

    // First request: the model asks for the tool.
    let (first, first_sink) = stream_once(
        &provider,
        request(
            vec![ChatMessage::new(Role::User, "read notes.txt")],
            vec![tool.clone()],
        ),
    )
    .await;
    assert_eq!(first.tool_calls.len(), 1, "the endpoint asked for one call");
    assert_eq!(first.tool_calls[0].tool_name, "fs.read");
    assert_eq!(first_sink.tool_calls.len(), 1);

    // Second request: the same conversation, with the call and its answer in the history.
    let (second, _sink) = stream_once(
        &provider,
        request(
            vec![
                ChatMessage::new(Role::User, "read notes.txt"),
                ChatMessage::new(Role::Assistant, "").with_tool_calls(vec![WireToolCall {
                    id: "call_1".to_string(),
                    name: "fs.read".to_string(),
                    arguments: "{\"path\":\"notes.txt\"}".to_string(),
                }]),
                ChatMessage::new(Role::Tool, "line one").answering("call_1"),
            ],
            vec![tool],
        ),
    )
    .await;
    assert_eq!(second.text, "the file says one line");

    let recorded = endpoint.recorded();
    assert_eq!(recorded.len(), 2, "a tool round trip is two requests");
    for (index, one) in recorded.iter().enumerate() {
        assert!(
            !one.carries_authorization(),
            "request {} of the round trip carried a credential header:\n{}",
            index + 1,
            one.head
        );
    }
    // The round trip really was on the wire: the second body carries the call and its answer,
    // so "no header" is a fact about a real tool continuation, not about an empty request.
    assert!(
        recorded[1].body.contains("\"tool_calls\"") && recorded[1].body.contains("call_1"),
        "the assistant's call travels back: {}",
        recorded[1].body
    );
    assert!(
        recorded[1].body.contains("\"tool_call_id\":\"call_1\""),
        "and the tool's answer names the call it answers: {}",
        recorded[1].body
    );
    assert!(
        recorded[1].body.contains("\"tools\""),
        "the declarations are still offered: {}",
        recorded[1].body
    );
}

#[tokio::test]
async fn a_key_and_a_none_mode_never_travel_together() {
    // The pairing rule, asserted where it is enforced instead of over the wire: a key in hand
    // with `none` is a contradiction, and both directions of it are refused rather than sent.
    let endpoint = Endpoint::start(vec![text_stream("unused")]).await;
    assert!(
        OpenAiCompatProvider::with_key(endpoint.config(AuthMode::None), "sk-should-not-travel")
            .is_none(),
        "a `none` connection may not be built around a key"
    );
    assert!(
        OpenAiCompatProvider::without_key(endpoint.config(AuthMode::Bearer)).is_none(),
        "a bearer connection may not be built without one — that is what `none` states"
    );
    assert_eq!(
        endpoint.requests(),
        0,
        "neither refusal touched the network"
    );
}

#[tokio::test]
async fn a_none_connection_is_built_from_the_environment_without_reading_it() {
    // `from_env` is the launch path: for `none` it must not require — or even consult — the
    // variable, because the mode's whole point is that there is no key to find.
    const ABSENT: &str = "PET_HARNESS_TEST_AUTH_NONE_KEY_NEVER_SET";
    std::env::remove_var(ABSENT);
    let endpoint = Endpoint::start(vec![text_stream("unused")]).await;
    let mut config = endpoint.config(AuthMode::None);
    config.api_key_env = ABSENT.to_string();
    let provider = OpenAiCompatProvider::from_env(config)
        .expect("a `none` connection needs no key in the environment");
    assert_eq!(
        provider.model_limits().map(|limits| limits.context_window),
        Some(32_768)
    );
}

/// A listing that declares nothing is not a licence to send a key: the request still carries no
/// header when the mode says so, whatever the endpoint answers.
#[tokio::test]
async fn a_listing_that_declares_nothing_still_sends_no_header() {
    let endpoint = Endpoint::start(vec![text_stream("unused")]).await;
    let (declared, capabilities) = discover_model(
        &endpoint.base_url,
        "a-model-not-in-the-listing",
        Credential::none(),
        5_000,
    )
    .await;
    assert!(
        declared
            .resolved(pet_providers::LimitSource::ProviderMetadata)
            .is_none(),
        "an unidentified model declares nothing"
    );
    assert!(capabilities.reasoning_efforts.is_none());
    let recorded = endpoint.recorded();
    assert_eq!(recorded.len(), 1);
    assert!(!recorded[0].carries_authorization(), "{}", recorded[0].head);
}

/// The mode is a field, not a guess: `Value`-level round trip through the same spelling a
/// document and a command line use, so a snapshot cannot invent a third one.
#[test]
fn the_mode_a_connection_states_is_the_mode_that_gets_read() {
    for (text, expected) in [("bearer", AuthMode::Bearer), ("none", AuthMode::None)] {
        assert_eq!(AuthMode::parse(text), Some(expected));
        let written: Value = serde_json::to_value(expected).expect("serialize");
        assert_eq!(written, Value::String(text.to_string()));
    }
}
