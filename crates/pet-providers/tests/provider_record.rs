//! The record side, end to end: a real recorder writes a fixture file, the file is read
//! back by the replay reader, and `ReplayProvider` answers from it.
//!
//! Two capture points are covered: a live provider's event stream
//! (`ProviderRecorder`), and the bytes of one exchange captured at the socket
//! (`WireRecorder`, the one the harness turn fixture uses).

use std::path::PathBuf;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

use pet_kernel::canonical::canonicalize;
use pet_kernel::ports::{
    ChatMessage, FinishReason, ModelLimits, Provider, ProviderErrorClass, ProviderRequest,
    ProviderSink, RecordingSink, Role, ToolCallDraft, Usage, WireToolCall,
};
use pet_kernel::CancelToken;
use pet_providers::fault::StreamFault;
use pet_providers::provider_record::{
    ProviderRecorder, RecordError, RecordedRequestIn, RecordedResponseIn, WireRecorder,
};
use pet_providers::provider_replay::{
    FixtureCodec, NormalizationKind, ReplayClock, ReplayFinish, ReplayFixture, ReplayProvider,
    ReplayRequestMatch, ReplayResponse, ResponseFraming, REPLAY_FIXTURE_MULTI_REQUEST_VERSION,
    REPLAY_FIXTURE_VERSION,
};
use pet_providers::script::{Script, ScriptedProvider, ScriptedTurn};
use pet_providers::{AuthMode, OpenAiCompatConfig, OpenAiCompatProvider};

/// A value that must never appear in a fixture file. Shaped like a real key so a
/// recorder that redacts by pattern rather than by provenance has to actually work.
const SECRET: &str = "sk-live-7f3a9c2b4d6e8f0a1b3c5d7e9f1a3b5c";

/// The answer a real endpoint would stream, byte for byte: two text deltas, a finish
/// reason, a usage report and the terminator.
const ANSWER_STREAM: &str = concat!(
    "data: {\"id\":\"chatcmpl-1\",\"object\":\"chat.completion.chunk\",",
    "\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"Hel\"}}]}\n\n",
    "data: {\"id\":\"chatcmpl-1\",\"object\":\"chat.completion.chunk\",",
    "\"choices\":[{\"index\":0,\"delta\":{\"content\":\"lo\"}}]}\n\n",
    "data: {\"id\":\"chatcmpl-1\",\"object\":\"chat.completion.chunk\",",
    "\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n",
    "data: {\"id\":\"chatcmpl-1\",\"object\":\"chat.completion.chunk\",\"choices\":[],",
    "\"usage\":{\"prompt_tokens\":120,\"completion_tokens\":7,\"total_tokens\":127}}\n\n",
    "data: [DONE]\n\n"
);

fn temp_path(label: &str) -> PathBuf {
    std::env::temp_dir().join(format!(
        "pet-provider-record-{label}-{}.json",
        std::process::id()
    ))
}

fn request(text: &str) -> ProviderRequest {
    ProviderRequest {
        request_id: "request:r1".into(),
        provider_id: "test-scripted".into(),
        model_id: "test-model".into(),
        messages: vec![ChatMessage::new(Role::User, text)],
        tools: vec![],
        max_tokens: 64,
        reasoning_enabled: false,
        attempts_remaining: u32::MAX,
        deadline_ms: None,
    }
}

#[derive(Debug, PartialEq)]
enum Event {
    Text(String),
    Reasoning(String),
    ToolCall(String, serde_json::Value),
    Usage(Usage),
    Pruned(usize),
}

#[derive(Default)]
struct TraceSink {
    events: Vec<Event>,
}

impl TraceSink {
    fn summary(&self) -> Vec<String> {
        self.events
            .iter()
            .map(|event| match event {
                Event::Text(delta) => format!("text:{delta}"),
                Event::Reasoning(delta) => format!("reasoning:{delta}"),
                Event::ToolCall(name, arguments) => format!("tool:{name}:{arguments}"),
                Event::Usage(usage) => {
                    format!("usage:{}:{}", usage.input_tokens, usage.output_tokens)
                }
                Event::Pruned(count) => format!("pruned:{count}"),
            })
            .collect()
    }
}

impl ProviderSink for TraceSink {
    fn on_text(&mut self, delta: &str) {
        self.events.push(Event::Text(delta.to_string()));
    }

    fn on_reasoning(&mut self, delta: &str) {
        self.events.push(Event::Reasoning(delta.to_string()));
    }

    fn on_tool_call(&mut self, draft: ToolCallDraft) {
        self.events
            .push(Event::ToolCall(draft.tool_name, draft.arguments));
    }

    fn on_usage(&mut self, usage: Usage) {
        self.events.push(Event::Usage(usage));
    }

    fn on_pruned_tool_calls(&mut self, count: usize) {
        self.events.push(Event::Pruned(count));
    }
}

#[tokio::test]
async fn a_recorded_session_replays_its_events_usage_and_terminal() {
    let path = temp_path("roundtrip");
    let _ = std::fs::remove_file(&path);
    let live = ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::fail_with(ProviderErrorClass::RateLimited, "slow down"),
        ScriptedTurn::text("hello from the record"),
    ]));
    let recorder =
        ProviderRecorder::new(live, &path, "record-e2e", "openai_chat").with_clock(ReplayClock {
            now_ms: 40,
            advances_ms: vec![0, 0],
        });

    let ask = request("hello");
    let mut live_first = TraceSink::default();
    let refused = recorder
        .stream(ask.clone(), &mut live_first, CancelToken::new())
        .await;
    let refused = refused.unwrap_err();
    assert_eq!(refused.class, ProviderErrorClass::RateLimited);
    assert!(refused.observed_usage.is_none());
    let mut live_second = TraceSink::default();
    let promised = recorder
        .stream(ask.clone(), &mut live_second, CancelToken::new())
        .await
        .expect("the second call answers");
    let written = recorder.finish().expect("the record is written");

    assert_eq!(written.clock.now_ms, 40);
    assert_eq!(written.clock.advances_ms, vec![0, 0]);
    assert_eq!(written.retry_responses.len(), 2);
    assert_eq!(written.retry_responses[0].usage, None);
    assert_eq!(
        written.retry_responses[1].usage.as_ref(),
        Some(&promised.usage)
    );
    assert!(!live_second.summary().is_empty());

    let saved = ReplayFixture::load(&path).expect("the file reads back through the replay reader");
    let replay = ReplayProvider::new(saved);
    let mut replay_first = TraceSink::default();
    let replayed_refusal = replay
        .stream(ask.clone(), &mut replay_first, CancelToken::new())
        .await;
    let replayed_refusal = replayed_refusal.unwrap_err();
    assert_eq!(replayed_refusal.class, ProviderErrorClass::RateLimited);
    assert_eq!(replayed_refusal.observed_usage, refused.observed_usage);
    let mut replay_second = TraceSink::default();
    let replayed = replay
        .stream(ask.clone(), &mut replay_second, CancelToken::new())
        .await
        .expect("the replay answers");

    assert_eq!(replay_first.summary(), live_first.summary());
    assert_eq!(replay_second.summary(), live_second.summary());
    assert_eq!(replayed.usage, promised.usage);
    assert_eq!(replayed.usage, Usage::reported(10, 10));
    assert_eq!(replayed.text, promised.text);
    assert_eq!(replayed.finish_reason, promised.finish_reason);
    assert_eq!(replayed.finish_reason, FinishReason::Stop);
    assert_eq!(
        replay.now_ms(),
        40,
        "the replay runs on the recorded clock, not the wall clock"
    );

    // The same file again: a recording of a 429 and its retry is answered the same way by
    // every replay of it, and the retry bound is the request's own recorded attempts.
    let second_replay =
        ReplayProvider::new(ReplayFixture::load(&path).expect("the file reads back again"));
    let mut second_first = TraceSink::default();
    let refused_again = second_replay
        .stream(ask.clone(), &mut second_first, CancelToken::new())
        .await
        .unwrap_err();
    assert_eq!(refused_again.class, ProviderErrorClass::RateLimited);
    assert!(
        second_replay.retry_available(),
        "the recorded retry is behind the 429"
    );
    let mut second_second = TraceSink::default();
    let replayed_again = second_replay
        .stream(ask.clone(), &mut second_second, CancelToken::new())
        .await
        .expect("the second replay answers too");
    assert_eq!(second_second.summary(), replay_second.summary());
    assert_eq!(replayed_again.usage, promised.usage);
    assert_eq!(replayed_again.text, promised.text);
    assert_eq!(replayed_again.finish_reason, promised.finish_reason);
    let _ = std::fs::remove_file(&path);
}

fn replay_fixture(request: &ProviderRequest, protocol: &str) -> ReplayFixture {
    ReplayFixture {
        format_version: REPLAY_FIXTURE_VERSION,
        fixture_id: "test-fixture".into(),
        provider_protocol: protocol.into(),
        request_match: Some(ReplayRequestMatch {
            canonical_digest: ReplayFixture::request_digest(request).expect("the request digests"),
        }),
        responses: vec![
            ReplayResponse::Text {
                delta: "hel".into(),
            },
            ReplayResponse::Text { delta: "lo".into() },
            ReplayResponse::Complete {
                finish_reason: ReplayFinish::Stop,
                pruned_tool_calls: None,
            },
        ],
        usage: vec![Usage::reported(9, 2)],
        faults: vec![],
        clock: ReplayClock::default(),
        retry_responses: vec![],
        provider_id: "test-scripted".into(),
        model_id: "test-model".into(),
        limits: None,
        capabilities: None,
        normalizations: vec![],
        exchanges: vec![],
        requests: vec![],
    }
}

/// Recording a replay-backed call keeps the reader's own wire shape: the delta
/// boundaries, the terminal event appended after them, and the usage it reported.
#[tokio::test]
async fn a_recorded_replay_keeps_its_wire_shape_and_usage() {
    let path = temp_path("replay-wire");
    let _ = std::fs::remove_file(&path);
    let ask = request("hello");
    let live = ReplayProvider::new(replay_fixture(&ask, "openai_chat"));
    let recorder = ProviderRecorder::new(live, &path, "recorded", "openai_chat");
    let mut recorded_sink = TraceSink::default();
    let recorded_outcome = recorder
        .stream(ask.clone(), &mut recorded_sink, CancelToken::new())
        .await
        .expect("the replay-backed call answers");
    let written = recorder.finish().expect("the record is written");

    assert_eq!(
        serde_json::to_value(&written.responses).expect("the responses serialise"),
        serde_json::json!([
            {"kind": "text", "delta": "hel"},
            {"kind": "text", "delta": "lo"},
            {"kind": "complete", "finish_reason": "stop"},
        ]),
        "the deltas keep their boundaries and the terminal event is appended"
    );
    assert_eq!(written.usage, vec![Usage::reported(9, 2)]);
    assert!(written.retry_responses.is_empty());

    let saved = ReplayFixture::load(&path).expect("the file reads back through the replay reader");
    let replay = ReplayProvider::new(saved);
    let mut replay_sink = TraceSink::default();
    let replay_outcome = replay
        .stream(ask, &mut replay_sink, CancelToken::new())
        .await
        .expect("the replay answers");

    assert_eq!(replay_sink.summary(), recorded_sink.summary());
    assert_eq!(replay_sink.summary(), ["text:hel", "text:lo", "usage:9:2"]);
    assert_eq!(replay_outcome.text, recorded_outcome.text);
    assert_eq!(replay_outcome.usage, recorded_outcome.usage);
    assert_eq!(replay_outcome.usage, Usage::reported(9, 2));
    assert_eq!(replay_outcome.finish_reason, recorded_outcome.finish_reason);
    assert_eq!(replay_outcome.finish_reason, FinishReason::Stop);
    let _ = std::fs::remove_file(&path);
}

/// A request that asks again after a tool result: the assistant message names the call and
/// the tool message answers it, both under the operation id the loop minted.
fn tool_round_request(operation_id: &str, result: &str) -> ProviderRequest {
    let mut ask = request("read corpus/f2.txt and report its token");
    ask.messages.push(
        ChatMessage::new(Role::Assistant, "").with_tool_calls(vec![WireToolCall {
            id: operation_id.into(),
            name: "fs.read".into(),
            arguments: "{\"path\":\"corpus/f2.txt\"}".into(),
        }]),
    );
    ask.messages
        .push(ChatMessage::new(Role::Tool, result).answering(operation_id));
    ask
}

/// One turn, two requests: the recorder keeps them apart and in order, and the replay
/// answers request 2 only after request 1 — with a freshly minted operation id.
#[tokio::test]
async fn a_turn_of_two_requests_is_recorded_in_order_and_replayed_in_order() {
    let path = temp_path("two-requests");
    let _ = std::fs::remove_file(&path);
    let live = ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("reading the file"),
        ScriptedTurn::text("the token is delta-42"),
    ]));
    let recorder = ProviderRecorder::new(live, &path, "two-requests", "scripted");

    let first = request("read corpus/f2.txt and report its token");
    let second = tool_round_request("operation:t1-1", "delta-42");
    for ask in [&first, &second] {
        let mut sink = TraceSink::default();
        recorder
            .stream(ask.clone(), &mut sink, CancelToken::new())
            .await
            .expect("the live turn asks twice");
    }
    let written = recorder.finish().expect("the record is written");

    assert_eq!(
        written.format_version, REPLAY_FIXTURE_MULTI_REQUEST_VERSION,
        "a turn of two requests is the version 3 shape"
    );
    assert_eq!(written.request_count(), 2);
    assert_eq!(written.attempt_count(), 2);
    assert!(
        written.request_match.is_none(),
        "the digests live in requests[], not in one top-level requestMatch"
    );
    assert_eq!(written.requests.len(), 2);
    assert_eq!(written.requests[0].attempts.len(), 1);
    assert_eq!(written.requests[1].attempts.len(), 1);
    assert_ne!(
        written.requests[0].request_match.canonical_digest,
        written.requests[1].request_match.canonical_digest,
        "the two requests really are two requests"
    );
    let pointers: Vec<&str> = written
        .normalizations
        .iter()
        .map(|site| site.pointer.as_str())
        .collect();
    assert_eq!(
        pointers,
        vec!["/messages/1/toolCalls/0/id", "/messages/2/toolCallId"],
        "the loop-minted ids are the only declared digest positions"
    );

    let saved = ReplayFixture::load(&path).expect("the file reads back");
    assert_eq!(saved.format_version, REPLAY_FIXTURE_MULTI_REQUEST_VERSION);
    let replay = ReplayProvider::new(saved);

    // Out of order: request 2 first is refused, and the refusal names the order.
    let mut sink = TraceSink::default();
    let error = replay
        .stream(second.clone(), &mut sink, CancelToken::new())
        .await
        .unwrap_err();
    assert!(
        error.message.starts_with("fixture_miss:"),
        "{}",
        error.message
    );
    assert!(
        error.message.contains("recorded request 2 (1-based)")
            && error.message.contains("request 1 is next"),
        "the refusal names the order: {}",
        error.message
    );
    assert!(
        error.message.contains("never falls back to the network"),
        "a miss is not a prompt to dial: {}",
        error.message
    );

    // In order — and the id is one this run minted, not the recorded one.
    let mut first_sink = TraceSink::default();
    let first_outcome = replay
        .stream(first.clone(), &mut first_sink, CancelToken::new())
        .await
        .expect("request 1 answers");
    assert_eq!(first_outcome.text, "reading the file");
    let fresh = tool_round_request("operation:t9-9", "delta-42");
    let mut second_sink = TraceSink::default();
    let second_outcome = replay
        .stream(fresh.clone(), &mut second_sink, CancelToken::new())
        .await
        .expect("request 2 answers, although its operation id is new");
    assert_eq!(second_outcome.text, "the token is delta-42");
    assert_eq!(second_outcome.attempts, 1);
    assert!(
        !replay.retry_available(),
        "one attempt was recorded per request"
    );

    // Backwards: request 1 again after request 2 is refused, not answered twice.
    let mut sink = TraceSink::default();
    let error = replay
        .stream(first, &mut sink, CancelToken::new())
        .await
        .unwrap_err();
    assert!(
        error.message.starts_with("fixture_miss:")
            && error.message.contains("recorded request 1 (1-based)")
            && error.message.contains("already served or passed"),
        "an earlier request may not stand in for a later one: {}",
        error.message
    );
    let _ = std::fs::remove_file(&path);
}

/// The declared positions are the *ids*, not the tool result: a changed answer is still a
/// miss, so the normalization narrows exactly one fact and nothing else.
#[tokio::test]
async fn a_changed_tool_result_is_still_a_miss() {
    let path = temp_path("tool-result-drift");
    let _ = std::fs::remove_file(&path);
    let live = ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("reading"),
        ScriptedTurn::text("done"),
    ]));
    let recorder = ProviderRecorder::new(live, &path, "tool-result-drift", "scripted");
    let first = request("read the file");
    let second = tool_round_request("operation:t1-1", "delta-42");
    for ask in [&first, &second] {
        let mut sink = TraceSink::default();
        recorder
            .stream(ask.clone(), &mut sink, CancelToken::new())
            .await
            .expect("the live turn asks twice");
    }
    recorder.finish().expect("the record is written");
    let replay = ReplayProvider::new(ReplayFixture::load(&path).expect("the file reads back"));

    let mut sink = TraceSink::default();
    replay
        .stream(request("read the file"), &mut sink, CancelToken::new())
        .await
        .expect("request 1 answers");
    let mut sink = TraceSink::default();
    let error = replay
        .stream(
            tool_round_request("operation:t9-9", "delta-43"),
            &mut sink,
            CancelToken::new(),
        )
        .await
        .unwrap_err();
    assert!(
        error.message.starts_with("fixture_miss:"),
        "{}",
        error.message
    );
    assert!(
        error
            .message
            .contains("matches none of the 2 recorded requests"),
        "the refusal says the request is unknown rather than close enough: {}",
        error.message
    );
    let _ = std::fs::remove_file(&path);
}

/// A failure replay cannot express still refuses the whole write, including when it
/// happens on a later request: the file would otherwise answer something the live turn
/// never got.
#[tokio::test]
async fn an_unrepresentable_failure_refuses_the_write_on_any_request() {
    let path = temp_path("unrepresentable");
    let _ = std::fs::remove_file(&path);
    let live = ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("first"),
        ScriptedTurn::fail_with(ProviderErrorClass::Transport, "socket reset"),
    ]));
    let recorder = ProviderRecorder::new(live, &path, "unrepresentable", "scripted");
    let first = request("first");
    let second = tool_round_request("operation:t1-1", "delta-42");
    for ask in [&first, &second] {
        let mut sink = TraceSink::default();
        let _ = recorder
            .stream(ask.clone(), &mut sink, CancelToken::new())
            .await;
    }
    let error = recorder.finish().expect_err("the record is refused");
    assert!(
        matches!(error, RecordError::Unrepresentable(_)),
        "an unrepresentable failure refuses rather than guesses: {error:?}"
    );
    assert!(
        error.to_string().contains("only as a 429 fault"),
        "the refusal says what replay can express: {error}"
    );
    assert!(!path.exists(), "nothing was written");
}

const BEARER: &str = "sk-live-7f3a9c2b4d6e8f0a1b3c5d7e9f1a3b5c";
const API_KEY: &str = "opaque-api-key-4c1d2e3f5a6b";
#[tokio::test]
async fn credentials_never_reach_the_record_file() {
    let path = std::env::temp_dir().join("pet-provider-record-redaction.json");
    let _ = std::fs::remove_file(&path);
    let echo = format!("ok {BEARER} {API_KEY}");
    let mut turn = ScriptedTurn::text(&echo);
    turn.chunk_chars = Some(echo.len());
    let live = ScriptedProvider::new(Script::new(vec![turn]));
    let recorder = ProviderRecorder::new(live, &path, "record-secrets", "openai_chat")
        .with_secret(BEARER)
        .with_secret(API_KEY);
    let mut sink = TraceSink::default();
    let ask = request(&format!(
        "authorization: Bearer {BEARER}; api_key={API_KEY}"
    ));
    recorder
        .stream(ask, &mut sink, CancelToken::new())
        .await
        .expect("the scripted call answers");
    recorder.finish().expect("the record is written");

    let text = std::fs::read_to_string(&path).expect("the record reads back");
    for secret in [BEARER, API_KEY] {
        assert!(
            !text.contains(secret),
            "a credential reached the file: {text}"
        );
    }
    for field in [
        "\"authorization\"",
        "\"api_key\"",
        "\"headers\"",
        "\"cookie\"",
    ] {
        assert!(
            !text.contains(field),
            "a credential field name reached the file: {text}"
        );
    }
    assert!(
        text.contains("<redacted"),
        "the answer was scrubbed rather than dropped: {text}"
    );
    let saved = ReplayFixture::load(&path).expect("still a fixture the replay reader accepts");
    assert_eq!(saved.fixture_id, "record-secrets");
}

/// The recorder has no clock of its own and awaits no timer: the fixture states the
/// virtual clock its caller declared, and nothing in the record module reaches for a
/// wall clock. This is the check the transport backoff cannot offer while its waiter
/// stays un-injectable.
#[test]
fn recording_reads_no_clock_and_waits_on_no_timer() {
    let source = include_str!("../src/provider_record.rs");
    for forbidden in [
        "tokio::time",
        "Instant::now",
        "now_epoch_millis",
        "std::thread::sleep",
    ] {
        assert!(
            !source.contains(forbidden),
            "the record side must not use {forbidden}"
        );
    }
}

// ---------------------------------------------------------------------------------
// Wire recording: one exchange captured at the socket
// ---------------------------------------------------------------------------------

fn limits() -> ModelLimits {
    ModelLimits::declared(131_072, 8_192).expect("declared limits")
}

/// The codec a wire fixture is recorded and replayed through: the adapter's own encoder
/// and decoder, with no credential and no endpoint to dial.
fn openai_codec() -> OpenAiCompatProvider {
    let mut config = OpenAiCompatConfig::new("http://127.0.0.1:1/v1", "test-model", limits());
    config.auth_mode = AuthMode::None;
    OpenAiCompatProvider::without_key(config).expect("a codec with no credential")
}

fn wire_recorder(label: &str) -> WireRecorder {
    WireRecorder::new(
        label,
        "openai_chat",
        "openai:m",
        "test-model",
        Some(limits()),
    )
}

fn request_in(codec: &OpenAiCompatProvider, ask: &ProviderRequest) -> RecordedRequestIn {
    RecordedRequestIn {
        method: "POST".to_string(),
        path: "/v1/chat/completions".to_string(),
        header_names: vec!["authorization".to_string(), "content-type".to_string()],
        body: codec.encode_body(ask),
    }
}

fn response_in(body: &str, usage: Option<Usage>) -> RecordedResponseIn {
    RecordedResponseIn {
        status: 200,
        header_names: vec!["set-cookie".to_string(), "content-type".to_string()],
        body: body.to_string(),
        framing: ResponseFraming::Sse,
        usage,
        failure: None,
        attempts: Some(1),
    }
}

/// Serves exactly one request, capturing the body it received, then stops listening:
/// after that the only copy of the answer is the fixture file.
async fn serve_once(
    answer: String,
    captured: Arc<Mutex<Option<Vec<u8>>>>,
    connections: Arc<AtomicUsize>,
) -> String {
    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let address = listener.local_addr().expect("address");
    tokio::spawn(async move {
        let Ok((mut stream, _)) = listener.accept().await else {
            return;
        };
        connections.fetch_add(1, Ordering::SeqCst);
        let body = read_body(&mut stream).await;
        *captured.lock().expect("captured") = Some(body);
        let reply = format!(
            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\n\
             Connection: close\r\n\r\n{answer}",
            answer.len()
        );
        let _ = stream.write_all(reply.as_bytes()).await;
        let _ = stream.flush().await;
        let _ = stream.shutdown().await;
    });
    format!("http://{address}/v1")
}

async fn read_body(stream: &mut TcpStream) -> Vec<u8> {
    let mut buffer = Vec::new();
    let mut chunk = [0u8; 1_024];
    let head_end = loop {
        match stream.read(&mut chunk).await {
            Ok(0) | Err(_) => return Vec::new(),
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
        if let Some(at) = find(&buffer, b"\r\n\r\n") {
            break at + 4;
        }
        if buffer.len() > 64 * 1_024 {
            return Vec::new();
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
    buffer[head_end..].to_vec()
}

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack
        .windows(needle.len())
        .position(|window| window == needle)
}

/// The load-bearing claim: the fixture's request body is the bytes the socket received,
/// and replaying it reproduces the answer and the measurement after the socket is gone.
#[tokio::test]
async fn a_wire_record_is_what_the_socket_received_and_replays_without_it() {
    let path = temp_path("wire-roundtrip");
    let _ = std::fs::remove_file(&path);
    let captured = Arc::new(Mutex::new(None));
    let connections = Arc::new(AtomicUsize::new(0));
    let base_url = serve_once(
        ANSWER_STREAM.to_string(),
        Arc::clone(&captured),
        Arc::clone(&connections),
    )
    .await;
    let config = OpenAiCompatConfig::new(&base_url, "test-model", limits());
    let live = OpenAiCompatProvider::with_key(config, SECRET).expect("provider");
    let ask = request("hello");
    let mut live_sink = RecordingSink::default();
    let answered = live
        .stream(ask.clone(), &mut live_sink, CancelToken::new())
        .await
        .expect("live answer");
    assert_eq!(answered.text, "Hello");

    let served = captured
        .lock()
        .expect("captured")
        .clone()
        .expect("the request arrived");
    assert_eq!(
        String::from_utf8_lossy(&served),
        canonicalize(&live.encode_body(&ask)).expect("canonical"),
        "the adapter's encoder must be the wire body, byte for byte"
    );

    let mut recorder = wire_recorder("openai-chat-basic");
    let sequence = recorder.record(
        RecordedRequestIn {
            method: "POST".to_string(),
            path: "/v1/chat/completions".to_string(),
            header_names: vec!["authorization".to_string(), "content-type".to_string()],
            body: serde_json::from_slice(&served).expect("the wire body is JSON"),
        },
        response_in(ANSWER_STREAM, Some(answered.usage.clone())),
    );
    assert_eq!(sequence, 1);
    let written = recorder.finish(&path, &[SECRET]).expect("written");
    assert_eq!(written.format_version, REPLAY_FIXTURE_VERSION);

    let sockets_before = connections.load(Ordering::SeqCst);
    let replay = ReplayProvider::wired(
        ReplayFixture::load(&path).expect("the fixture reads back"),
        Arc::new(openai_codec()),
    )
    .expect("an openai_chat fixture replayed by its own codec");
    let mut replayed_sink = RecordingSink::default();
    let outcome = replay
        .stream(ask, &mut replayed_sink, CancelToken::new())
        .await
        .expect("replay answers");
    assert_eq!(outcome.text, "Hello");
    assert_eq!(outcome.finish_reason, FinishReason::Stop);
    assert_eq!(
        outcome.usage, answered.usage,
        "the usage measurement must replay as the same number"
    );
    assert_eq!(outcome.usage.measured_total(), Some(127));
    assert_eq!(
        connections.load(Ordering::SeqCst),
        sockets_before,
        "replay opened no socket"
    );
    assert_eq!(replay.call_count(), 1);
    let decisions = replay.decisions();
    assert_eq!(decisions.len(), 1);
    assert!(
        decisions[0].byte_identical,
        "the replayed request is byte-identical to the recording"
    );
    assert!(decisions[0].normalized_pointers_differing.is_empty());
    assert_eq!(decisions[0].status, 200);
    let _ = std::fs::remove_file(&path);
}

#[tokio::test]
async fn an_unseen_wire_request_is_a_typed_miss() {
    let path = temp_path("wire-miss");
    let _ = std::fs::remove_file(&path);
    let codec = openai_codec();
    let mut recorder = wire_recorder("openai-chat-basic");
    recorder.record(
        request_in(&codec, &request("hello")),
        response_in(ANSWER_STREAM, Some(Usage::reported(120, 7))),
    );
    recorder.finish(&path, &[SECRET]).expect("written");

    let replay = ReplayProvider::wired(
        ReplayFixture::load(&path).expect("reads"),
        Arc::new(openai_codec()),
    )
    .expect("wired");
    let mut sink = RecordingSink::default();
    let error = replay
        .stream(request("goodbye"), &mut sink, CancelToken::new())
        .await
        .expect_err("an unseen request must not be answered");
    assert!(
        error.message.starts_with("fixture_miss"),
        "the failure must name itself: {:?}",
        error.message
    );
    assert!(
        error.message.contains("goodbye"),
        "the miss must quote the request it could not serve: {:?}",
        error.message
    );
    assert!(
        error.message.contains("openai-chat-basic"),
        "the miss must name the fixture: {:?}",
        error.message
    );
    assert!(
        error.message.contains("differs at"),
        "the miss must name where the closest request differs: {:?}",
        error.message
    );
    assert!(sink.text.is_empty(), "nothing was answered");
    assert_eq!(replay.call_count(), 1);
    let _ = std::fs::remove_file(&path);
}

/// An encoder whose body puts the request id and the prompt at known positions, so a test
/// can move exactly one declared position, or one undeclared one.
struct ProbeCodec;

impl FixtureCodec for ProbeCodec {
    fn protocol(&self) -> &'static str {
        "probe"
    }

    fn encode(&self, request: &ProviderRequest) -> Value {
        let prompt = request
            .messages
            .last()
            .map(|message| message.text.clone())
            .unwrap_or_default();
        json!({
            "model": request.model_id,
            "clientRequestId": request.request_id,
            "prompt": prompt,
        })
    }

    fn decode(
        &self,
        request: &ProviderRequest,
        body: &str,
        sink: &mut dyn ProviderSink,
    ) -> Result<pet_kernel::ports::ProviderOutcome, StreamFault> {
        openai_codec().decode_recorded(request, body, sink)
    }
}

#[tokio::test]
async fn only_declared_wire_positions_may_differ() {
    let path = temp_path("wire-normalize");
    let _ = std::fs::remove_file(&path);
    let mut recorder = WireRecorder::new(
        "probe-normalize",
        "probe",
        "probe:p",
        "test-model",
        Some(limits()),
    );
    recorder.declare_normalization(
        "/clientRequestId",
        NormalizationKind::Id,
        "the loop mints a fresh request id",
    );
    recorder.record(
        RecordedRequestIn {
            method: "POST".to_string(),
            path: "/probe".to_string(),
            header_names: vec!["content-type".to_string()],
            body: ProbeCodec.encode(&request("hello")),
        },
        response_in(ANSWER_STREAM, Some(Usage::reported(120, 7))),
    );
    recorder.finish(&path, &[SECRET]).expect("written");

    let replay = ReplayProvider::wired(
        ReplayFixture::load(&path).expect("reads"),
        Arc::new(ProbeCodec),
    )
    .expect("wired");
    // Same prompt, different request id: exactly the one declared position moved.
    let mut second = request("hello");
    second.request_id = "request:second".to_string();
    let mut sink = RecordingSink::default();
    let outcome = replay
        .stream(second, &mut sink, CancelToken::new())
        .await
        .expect("the declared position may move");
    assert_eq!(outcome.text, "Hello");
    let decision = &replay.decisions()[0];
    assert!(!decision.byte_identical, "the declared position did move");
    assert_eq!(
        decision.normalized_pointers_differing,
        vec!["/clientRequestId".to_string()],
        "only the declared position is reported as moved"
    );

    // Now move a position nobody declared: the prompt itself.
    let mut sink = RecordingSink::default();
    let error = replay
        .stream(request("goodbye"), &mut sink, CancelToken::new())
        .await
        .expect_err("an undeclared difference is a miss");
    assert!(
        error.message.starts_with("fixture_miss"),
        "got {:?}",
        error.message
    );
    assert!(
        error.message.contains("/prompt"),
        "the refusal must name the position that drifted: {:?}",
        error.message
    );
    let _ = std::fs::remove_file(&path);
}

#[tokio::test]
async fn credentials_never_reach_a_wire_record() {
    let path = temp_path("wire-secrets");
    let _ = std::fs::remove_file(&path);
    let mut body = openai_codec().encode(&request("hello"));
    body["api_key"] = json!(SECRET);
    let mut leaked = ANSWER_STREAM.to_string();
    leaked.push_str(&format!("data: {{\"echo\":\"{SECRET}\"}}\n\n"));
    let mut recorder = wire_recorder("openai-chat-secrets").with_secret(SECRET);
    recorder.record(
        RecordedRequestIn {
            method: "POST".to_string(),
            path: "/v1/chat/completions".to_string(),
            header_names: vec!["authorization".to_string(), "content-type".to_string()],
            body,
        },
        RecordedResponseIn {
            status: 200,
            header_names: vec!["set-cookie".to_string(), "content-type".to_string()],
            body: leaked,
            framing: ResponseFraming::Sse,
            usage: Some(Usage::reported(120, 7)),
            failure: None,
            attempts: Some(1),
        },
    );
    let written = recorder.finish(&path, &[SECRET]).expect("written");
    let text = std::fs::read_to_string(&path).expect("read back");
    assert!(
        !text.contains(SECRET),
        "the credential reached the file: {text}"
    );
    let exchange = &written.exchanges[0];
    assert!(
        !exchange
            .request
            .header_names
            .iter()
            .any(|name| name.contains("auth") || name.contains("key") || name.contains("cookie")),
        "credential header names are dropped: {:?}",
        exchange.request.header_names
    );
    assert!(
        exchange.request.body.get("api_key").is_none(),
        "a credential field in the body is dropped: {:?}",
        exchange.request.body
    );
    assert!(
        !exchange.response.body.contains(SECRET),
        "a credential echoed by the endpoint is scrubbed from the recorded body"
    );
    assert!(
        exchange
            .response
            .header_names
            .iter()
            .all(|name| name != "set-cookie"),
        "a response credential header name is dropped too: {:?}",
        exchange.response.header_names
    );
    let _ = std::fs::remove_file(&path);
}

/// The backstop that does not depend on the caller declaring anything: a credential-shaped
/// token in the request body refuses the whole write, and leaves no file behind.
#[test]
fn an_undeclared_credential_shape_refuses_the_write() {
    let path = temp_path("wire-shape");
    let _ = std::fs::remove_file(&path);
    let mut recorder = wire_recorder("openai-chat-leak");
    recorder.record(
        RecordedRequestIn {
            method: "POST".to_string(),
            path: "/v1/chat/completions".to_string(),
            header_names: vec!["content-type".to_string()],
            body: json!({"model": "test-model", "note": SECRET}),
        },
        response_in("data: [DONE]\n\n", None),
    );
    let error = recorder
        .finish(&path, &[])
        .expect_err("a fixture carrying a credential shape must not be written");
    assert!(matches!(error, RecordError::Secret { .. }), "{error:?}");
    assert!(!path.exists(), "nothing is written when the check fails");
}

#[tokio::test]
async fn a_recorded_wire_failure_replays_as_itself() {
    let path = temp_path("wire-failure");
    let _ = std::fs::remove_file(&path);
    let mut recorder = wire_recorder("openai-chat-429");
    recorder.record(
        request_in(&openai_codec(), &request("hello")),
        RecordedResponseIn {
            status: 429,
            header_names: vec!["retry-after".to_string()],
            body: "{\"error\":{\"message\":\"rate limited\"}}".to_string(),
            framing: ResponseFraming::Json,
            usage: None,
            failure: Some(pet_providers::provider_replay::RecordedFailure {
                class: ProviderErrorClass::RateLimited,
                stage: None,
                message: "HTTP 429: rate limited".to_string(),
            }),
            attempts: Some(2),
        },
    );
    recorder.finish(&path, &[SECRET]).expect("written");

    let replay = ReplayProvider::wired(
        ReplayFixture::load(&path).expect("reads"),
        Arc::new(openai_codec()),
    )
    .expect("wired");
    let mut sink = RecordingSink::default();
    let error = replay
        .stream(request("hello"), &mut sink, CancelToken::new())
        .await
        .expect_err("a recorded failure is still a failure");
    assert_eq!(error.class, ProviderErrorClass::RateLimited);
    assert_eq!(error.attempts, 2);
    assert!(error.message.contains("rate limited"), "{}", error.message);
    let _ = std::fs::remove_file(&path);
}

#[tokio::test]
async fn a_second_identical_wire_call_needs_a_second_exchange() {
    let path = temp_path("wire-repeat");
    let _ = std::fs::remove_file(&path);
    let codec = openai_codec();
    let mut recorder = wire_recorder("openai-chat-repeat");
    for _ in 0..2 {
        recorder.record(
            request_in(&codec, &request("hello")),
            response_in(ANSWER_STREAM, Some(Usage::reported(120, 7))),
        );
    }
    recorder.finish(&path, &[SECRET]).expect("written");

    let replay = ReplayProvider::wired(
        ReplayFixture::load(&path).expect("reads"),
        Arc::new(openai_codec()),
    )
    .expect("wired");
    for sequence in 1..=2 {
        let mut sink = RecordingSink::default();
        replay
            .stream(request("hello"), &mut sink, CancelToken::new())
            .await
            .expect("each recorded answer is served once");
        assert_eq!(
            replay.decisions().last().expect("a decision").sequence,
            sequence
        );
    }
    let mut sink = RecordingSink::default();
    let error = replay
        .stream(request("hello"), &mut sink, CancelToken::new())
        .await
        .expect_err("a third identical call has no answer left");
    assert!(
        error.message.contains("already served"),
        "the miss must say the request was served already: {:?}",
        error.message
    );
    let _ = std::fs::remove_file(&path);
}

/// What a wire fixture looks like on disk: versioned, digests for both spellings of the
/// request, declared normalization sites, no request match, no header values.
#[test]
fn a_wire_fixture_carries_its_version_digests_and_normalizations() {
    let path = temp_path("wire-format");
    let _ = std::fs::remove_file(&path);
    let mut recorder = wire_recorder("openai-chat-format");
    recorder.declare_normalization(
        "/messages/0/content",
        NormalizationKind::Id,
        "the prompt is asserted on, not compared",
    );
    recorder.record(
        request_in(&openai_codec(), &request("hello")),
        response_in(ANSWER_STREAM, Some(Usage::reported(120, 7))),
    );
    recorder.finish(&path, &[SECRET]).expect("written");

    let text = std::fs::read_to_string(&path).expect("read back");
    let document: Value = serde_json::from_str(&text).expect("the fixture is JSON");
    assert_eq!(document["formatVersion"], REPLAY_FIXTURE_VERSION);
    assert!(document.get("requestMatch").is_none());
    assert_eq!(document["normalizations"][0]["kind"], "id");
    let exchange = &document["exchanges"][0];
    assert_eq!(exchange["sequence"], 1);
    for digest in ["rawDigest", "bodyDigest"] {
        let value = exchange["request"][digest]
            .as_str()
            .unwrap_or_else(|| panic!("request.{digest} must be a string"));
        assert!(
            value.starts_with("sha256:"),
            "{digest} is a digest: {value}"
        );
    }
    assert!(
        exchange["response"]["bodyDigest"]
            .as_str()
            .is_some_and(|digest| digest.starts_with("sha256:")),
        "the answer carries its digest"
    );
    assert_eq!(exchange["response"]["framing"], "sse");
    assert_eq!(exchange["request"]["headerNames"], json!(["content-type"]));
    let loaded = ReplayFixture::load(&path).expect("the writer's own reader accepts it");
    assert_eq!(loaded.exchanges.len(), 1);
    assert_eq!(loaded.normalizations.len(), 1);
    let _ = std::fs::remove_file(&path);
}

#[tokio::test]
async fn a_recorded_usage_that_the_body_no_longer_measures_is_drift() {
    let path = temp_path("wire-usage-drift");
    let _ = std::fs::remove_file(&path);
    let mut recorder = wire_recorder("openai-chat-drift");
    recorder.record(
        request_in(&openai_codec(), &request("hello")),
        response_in(ANSWER_STREAM, Some(Usage::reported(1, 1))),
    );
    recorder.finish(&path, &[SECRET]).expect("written");

    let replay = ReplayProvider::wired(
        ReplayFixture::load(&path).expect("reads"),
        Arc::new(openai_codec()),
    )
    .expect("wired");
    let mut sink = RecordingSink::default();
    let error = replay
        .stream(request("hello"), &mut sink, CancelToken::new())
        .await
        .expect_err("a measured usage that the body does not reproduce is drift");
    assert!(
        error.message.starts_with("fixture_drift"),
        "{}",
        error.message
    );
    assert!(
        error.message.contains("was recorded with usage"),
        "{}",
        error.message
    );
    let _ = std::fs::remove_file(&path);
}

#[tokio::test]
async fn a_json_framed_success_is_refused_rather_than_decoded_as_sse() {
    let path = temp_path("wire-json-success");
    let _ = std::fs::remove_file(&path);
    let mut recorder = wire_recorder("openai-chat-json");
    recorder.record(
        request_in(&openai_codec(), &request("hello")),
        RecordedResponseIn {
            status: 200,
            header_names: vec!["content-type".to_string()],
            body: "{\"ok\":true}".to_string(),
            framing: ResponseFraming::Json,
            usage: None,
            failure: None,
            attempts: Some(1),
        },
    );
    recorder.finish(&path, &[SECRET]).expect("written");

    let replay = ReplayProvider::wired(
        ReplayFixture::load(&path).expect("reads"),
        Arc::new(openai_codec()),
    )
    .expect("wired");
    let mut sink = RecordingSink::default();
    let error = replay
        .stream(request("hello"), &mut sink, CancelToken::new())
        .await
        .expect_err("a JSON-framed success is not an answer this build decodes");
    assert!(
        error.message.contains("JSON-framed success"),
        "{}",
        error.message
    );
    let _ = std::fs::remove_file(&path);
}

#[tokio::test]
async fn a_non_success_status_without_a_failure_record_is_drift() {
    let path = temp_path("wire-status-drift");
    let _ = std::fs::remove_file(&path);
    let mut recorder = wire_recorder("openai-chat-status");
    recorder.record(
        request_in(&openai_codec(), &request("hello")),
        RecordedResponseIn {
            status: 500,
            header_names: vec!["content-type".to_string()],
            body: "{\"error\":{\"message\":\"boom\"}}".to_string(),
            framing: ResponseFraming::Json,
            usage: None,
            failure: None,
            attempts: Some(1),
        },
    );
    recorder.finish(&path, &[SECRET]).expect("written");

    let replay = ReplayProvider::wired(
        ReplayFixture::load(&path).expect("reads"),
        Arc::new(openai_codec()),
    )
    .expect("wired");
    let mut sink = RecordingSink::default();
    let error = replay
        .stream(request("hello"), &mut sink, CancelToken::new())
        .await
        .expect_err("a failure without its class is refused, not guessed");
    assert!(
        error.message.contains("no failure record"),
        "{}",
        error.message
    );
    let _ = std::fs::remove_file(&path);
}

struct PrunedLengthStubProvider;

impl pet_kernel::ports::Provider for PrunedLengthStubProvider {
    fn provider_id(&self) -> &str {
        "test-pruned-stub"
    }

    fn default_model_id(&self) -> &str {
        "test-pruned-model"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        ModelLimits::declared(131_072, 8_192).ok()
    }

    fn stream<'a>(
        &'a self,
        _request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> pet_kernel::ports::BoxFut<
        'a,
        Result<pet_kernel::ports::ProviderOutcome, pet_kernel::ports::ProviderError>,
    > {
        sink.on_text("preamble");
        sink.on_pruned_tool_calls(2);
        sink.on_usage(Usage::reported(10, 64));
        Box::pin(async move {
            Ok(pet_kernel::ports::ProviderOutcome {
                finish_reason: FinishReason::Length,
                usage: Usage::reported(10, 64),
                text: "preamble".to_string(),
                reasoning: String::new(),
                tool_calls: Vec::new(),
                attempts: 1,
            })
        })
    }
}

#[tokio::test]
async fn pruned_tool_call_count_forwards_live_records_optionally_and_replays_at_same_point() {
    let path = temp_path("pruned-length");
    let _ = std::fs::remove_file(&path);
    let ask = request("pruned work");
    let recorder = ProviderRecorder::new(PrunedLengthStubProvider, &path, "pruned", "openai_chat");

    let mut live_sink = TraceSink::default();
    let live_outcome = recorder
        .stream(ask.clone(), &mut live_sink, CancelToken::new())
        .await
        .expect("stub answers");
    assert_eq!(live_outcome.finish_reason, FinishReason::Length);
    assert_eq!(
        live_sink.summary(),
        vec!["text:preamble", "pruned:2", "usage:10:64"],
        "CaptureSink must forward pruned count to the live inner sink in adapter order"
    );

    let written = recorder.finish().expect("record finishes");
    let responses_json = serde_json::to_value(&written.responses).expect("serialize responses");
    assert_eq!(
        responses_json,
        serde_json::json!([
            {"kind": "text", "delta": "preamble"},
            {"kind": "complete", "finish_reason": "length", "pruned_tool_calls": 2},
        ]),
        "pruned count rides an optional field on the complete response event"
    );
    let saved = ReplayFixture::load(&path).expect("saved fixture loads");

    let replay = ReplayProvider::new(saved);
    let mut replay_sink = TraceSink::default();
    let replayed = replay
        .stream(ask, &mut replay_sink, CancelToken::new())
        .await
        .expect("replay answers");
    assert_eq!(replayed.finish_reason, FinishReason::Length);
    assert_eq!(
        replay_sink.summary(),
        live_sink.summary(),
        "replay must re-emit pruned count at the matching stream position without changing other events"
    );

    let _ = std::fs::remove_file(&path);
}

#[tokio::test]
async fn complete_event_without_pruned_field_defaults_to_zero_and_round_trips_unchanged() {
    let ask = request("legacy");
    let legacy = replay_fixture(&ask, "openai_chat");
    let json_before = serde_json::to_value(&legacy).expect("serialize legacy fixture");
    assert_eq!(
        json_before["responses"],
        serde_json::json!([
            {"kind": "text", "delta": "hel"},
            {"kind": "text", "delta": "lo"},
            {"kind": "complete", "finish_reason": "stop"},
        ]),
        "non-pruned recordings keep the exact legacy JSON with no extra key"
    );

    let loaded: ReplayFixture =
        serde_json::from_value(json_before.clone()).expect("legacy JSON deserializes");
    let replay = ReplayProvider::new(loaded.clone());
    let mut sink = TraceSink::default();
    let outcome = replay
        .stream(ask, &mut sink, CancelToken::new())
        .await
        .expect("legacy fixture replays");
    assert_eq!(outcome.finish_reason, FinishReason::Stop);
    assert!(
        !sink
            .summary()
            .iter()
            .any(|event| event.starts_with("pruned:")),
        "absent optional field must behave as zero pruned calls: {:?}",
        sink.summary()
    );
    assert_eq!(
        serde_json::to_value(&loaded).expect("re-serialize loaded fixture"),
        json_before,
        "round trip of a fixture without pruned count changes no JSON shape"
    );
}
