//! Record once, replay forever: the versioned wire fixture, its recorder, and the
//! provider that answers from it with no socket at all.
//!
//! What these tests are for, in one sentence each:
//!
//! * the bytes a real adapter put on a real socket are the bytes the fixture records
//!   (`the_recorded_body_is_what_the_wire_received`), so "canonical form" is not a
//!   second encoding invented by the fixture;
//! * replaying that fixture reproduces the answer and the usage measurement, after the
//!   endpoint that served it is gone (`a_live_round_trip_replays_without_its_socket`);
//! * a request the fixture never saw fails as a typed miss that names it, and never
//!   falls back to the network (`a_request_the_fixture_never_saw_is_a_typed_miss`);
//! * the declared normalization sites are the *only* positions allowed to differ
//!   (`only_declared_normalizations_may_differ`), and a change anywhere else is the
//!   drift this layer exists to catch;
//! * unknown fields are ignored, the format version is enforced
//!   (`unknown_fields_are_ignored_and_the_version_is_enforced`);
//! * no credential — header value, api key, bearer token — reaches the file
//!   (`credentials_never_reach_the_fixture_file`);
//! * a recorded failure replays as the same failure (`a_recorded_failure_replays_as_itself`).

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

use pet_kernel::ports::{
    ChatMessage, FinishReason, ModelLimits, Provider, ProviderErrorClass, ProviderRequest,
    RecordingSink, Role, Usage,
};
use pet_kernel::CancelToken;
use pet_providers::fixture::{
    FixtureCodec, FixtureError, FixtureProvider, FixtureRecorder, RecordedFailure,
    RecordedRequestIn, RecordedResponseIn, ResponseFraming, WireFixture,
};
use pet_providers::{OpenAiCompatConfig, OpenAiCompatProvider};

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
    let root = std::env::temp_dir().join(format!(
        "pet-fixture-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("temp root");
    root.join("fixture.json")
}

fn limits() -> ModelLimits {
    ModelLimits::declared(131_072, 8_192).expect("declared limits")
}

fn request(text: &str) -> ProviderRequest {
    ProviderRequest {
        request_id: "request:r1".to_string(),
        provider_id: "openai:m".to_string(),
        model_id: "test-model".to_string(),
        messages: vec![ChatMessage::new(Role::User, text)],
        tools: vec![],
        max_tokens: 512,
        reasoning_enabled: true,
        attempts_remaining: u32::MAX,
        deadline_ms: None,
    }
}

// ---------------------------------------------------------------------------------
// A loopback endpoint that captures the bytes it was sent.
// ---------------------------------------------------------------------------------

struct Captured {
    /// The raw request bytes after the header block: what the adapter actually sent.
    body: Vec<u8>,
    header_names: Vec<String>,
    path: String,
}

struct Stub {
    base_url: String,
    captured: Arc<Mutex<Vec<Captured>>>,
    stop: Arc<AtomicBool>,
    connections: Arc<AtomicUsize>,
}

impl Stub {
    async fn start(reply: String) -> Stub {
        let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
        let address = listener.local_addr().expect("address");
        let captured = Arc::new(Mutex::new(Vec::new()));
        let stop = Arc::new(AtomicBool::new(false));
        let connections = Arc::new(AtomicUsize::new(0));
        let sink = Arc::clone(&captured);
        let halted = Arc::clone(&stop);
        let counted = Arc::clone(&connections);
        tokio::spawn(async move {
            loop {
                if halted.load(Ordering::SeqCst) {
                    return;
                }
                let accepted = tokio::select! {
                    accepted = listener.accept() => accepted,
                    _ = tokio::time::sleep(std::time::Duration::from_millis(20)) => continue,
                };
                let Ok((stream, _)) = accepted else {
                    return;
                };
                counted.fetch_add(1, Ordering::SeqCst);
                let sink = Arc::clone(&sink);
                let reply = reply.clone();
                tokio::spawn(async move {
                    serve(stream, reply, sink).await;
                });
            }
        });
        Stub {
            base_url: format!("http://{address}/v1"),
            captured,
            stop,
            connections,
        }
    }

    fn provider(&self) -> OpenAiCompatProvider {
        let config = OpenAiCompatConfig::new(&self.base_url, "test-model", limits());
        OpenAiCompatProvider::with_key(config, SECRET).expect("provider")
    }

    /// Stops answering: after this call the only place the recorded answer exists is
    /// the fixture file, so a replay that succeeds proves it dialled nothing.
    fn shutdown(&self) {
        self.stop.store(true, Ordering::SeqCst);
    }

    fn connections(&self) -> usize {
        self.connections.load(Ordering::SeqCst)
    }

    fn only(&self) -> Captured {
        let captured = self.captured.lock().expect("captured");
        assert_eq!(captured.len(), 1, "one exchange was expected");
        Captured {
            body: captured[0].body.clone(),
            header_names: captured[0].header_names.clone(),
            path: captured[0].path.clone(),
        }
    }
}

async fn serve(mut stream: TcpStream, reply: String, sink: Arc<Mutex<Vec<Captured>>>) {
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
    let head = String::from_utf8_lossy(&buffer[..head_end]).to_string();
    let lowered = head.to_ascii_lowercase();
    let declared: usize = lowered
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
    let header_names: Vec<String> = head
        .lines()
        .skip(1)
        .filter_map(|line| line.split(':').next())
        .map(|name| name.trim().to_ascii_lowercase())
        .filter(|name| !name.is_empty())
        .collect();
    let path = head
        .lines()
        .next()
        .and_then(|line| line.split_whitespace().nth(1))
        .unwrap_or_default()
        .to_string();
    sink.lock().expect("captured").push(Captured {
        body: buffer[head_end..].to_vec(),
        header_names,
        path,
    });
    let _ = stream.write_all(reply.as_bytes()).await;
    let _ = stream.flush().await;
    let _ = stream.shutdown().await;
}

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack
        .windows(needle.len())
        .position(|window| window == needle)
}

fn sse_reply(body: &str) -> String {
    format!(
        "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\n\
         Connection: close\r\n\r\n{body}",
        body.len()
    )
}

/// Records the answer the stub served, from the bytes the stub actually received.
///
/// The body is read back out of the capture rather than re-encoded: a fixture whose
/// request is a second rendering of the same `Value` would agree with the adapter by
/// construction and prove nothing about what travelled.
fn record_served(stub: &Stub, recorder: &mut FixtureRecorder, usage: Option<Usage>) {
    let captured = stub.only();
    let body: serde_json::Value =
        serde_json::from_slice(&captured.body).expect("the wire body is JSON");
    let sequence = recorder.record(
        RecordedRequestIn {
            method: "POST".to_string(),
            path: captured.path.clone(),
            header_names: captured.header_names.clone(),
            body,
        },
        RecordedResponseIn {
            status: 200,
            header_names: vec!["content-type".to_string(), "content-length".to_string()],
            body: ANSWER_STREAM.to_string(),
            framing: ResponseFraming::Sse,
            usage,
            failure: None,
            attempts: Some(1),
        },
    );
    assert_eq!(sequence, 1);
}

/// An encoder for the normalization tests: it puts the request id and the prompt into
/// the body so a test can move exactly one declared position, or one undeclared one.
#[derive(Debug)]
struct ProbeEncoder;

impl FixtureCodec for ProbeEncoder {
    fn protocol(&self) -> &'static str {
        "probe"
    }

    fn encode(&self, request: &ProviderRequest) -> serde_json::Value {
        let prompt = request
            .messages
            .last()
            .map(|message| message.text.clone())
            .unwrap_or_default();
        serde_json::json!({
            "model": request.model_id,
            "clientRequestId": request.request_id,
            "prompt": prompt,
        })
    }

    fn decode(
        &self,
        request: &ProviderRequest,
        body: &str,
        sink: &mut dyn pet_kernel::ports::ProviderSink,
    ) -> Result<pet_kernel::ports::ProviderOutcome, pet_providers::StreamFault> {
        stub_encoder().decode_recorded(request, body, sink)
    }
}

// ---------------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------------

/// The load-bearing claim: the fixture's request body is the bytes the socket
/// received. Everything else is compared against this canonical form.
#[tokio::test]
async fn the_recorded_body_is_what_the_wire_received() {
    let stub = Stub::start(sse_reply(ANSWER_STREAM)).await;
    let provider = stub.provider();
    let ask = request("hello");
    let mut sink = RecordingSink::default();
    provider
        .stream(ask.clone(), &mut sink, CancelToken::new())
        .await
        .expect("live answer");

    let served = stub.only();
    let encoded = provider.encode_body(&ask);
    assert_eq!(
        String::from_utf8_lossy(&served.body),
        WireFixture::canonical(&encoded).expect("canonical"),
        "the adapter's encoder must be the wire body, byte for byte"
    );
}

#[tokio::test]
async fn a_live_round_trip_replays_without_its_socket() {
    let path = temp_path("roundtrip");
    let stub = Stub::start(sse_reply(ANSWER_STREAM)).await;
    let provider = stub.provider();
    let ask = request("hello");
    let mut live = RecordingSink::default();
    let answered = provider
        .stream(ask.clone(), &mut live, CancelToken::new())
        .await
        .expect("live answer");
    assert_eq!(answered.text, "Hello");
    assert_eq!(answered.finish_reason, FinishReason::Stop);

    let mut recorder = FixtureRecorder::new(
        "openai-chat-basic",
        "openai_chat",
        "openai:m",
        "test-model",
        Some(limits()),
    );
    record_served(&stub, &mut recorder, Some(answered.usage.clone()));
    recorder
        .finish(&path, &[SECRET])
        .expect("the fixture is written");

    // The endpoint that served the answer stops existing. From here on the only copy
    // of it is the file, so a replay that answers cannot have dialled anything.
    stub.shutdown();
    tokio::time::sleep(std::time::Duration::from_millis(80)).await;
    let connections = stub.connections();

    let fixture = WireFixture::load(&path).expect("the fixture reads back");
    let replay = FixtureProvider::new(fixture, Arc::new(stub.provider()));
    let mut replayed = RecordingSink::default();
    let outcome = replay
        .stream(ask, &mut replayed, CancelToken::new())
        .await
        .expect("replay answers");
    assert_eq!(outcome.text, "Hello");
    assert_eq!(outcome.finish_reason, FinishReason::Stop);
    assert_eq!(
        outcome.usage, answered.usage,
        "the usage measurement must replay as the same number"
    );
    assert_eq!(outcome.usage.measured_total(), Some(127));
    assert_eq!(connections, stub.connections(), "replay opened no socket");

    let decisions = replay.decisions();
    assert_eq!(decisions.len(), 1);
    assert!(
        decisions[0].byte_identical,
        "the replayed request is byte-identical to the recording"
    );
    assert!(decisions[0].normalized_pointers_differing.is_empty());
    assert_eq!(decisions[0].status, 200);
}

#[tokio::test]
async fn a_request_the_fixture_never_saw_is_a_typed_miss() {
    let path = temp_path("miss");
    let stub = Stub::start(sse_reply(ANSWER_STREAM)).await;
    let provider = stub.provider();
    let mut live = RecordingSink::default();
    let answered = provider
        .stream(request("hello"), &mut live, CancelToken::new())
        .await
        .expect("live answer");

    let mut recorder = FixtureRecorder::new(
        "openai-chat-basic",
        "openai_chat",
        "openai:m",
        "test-model",
        Some(limits()),
    );
    record_served(&stub, &mut recorder, Some(answered.usage.clone()));
    recorder.finish(&path, &[SECRET]).expect("written");
    stub.shutdown();

    let replay = FixtureProvider::new(
        WireFixture::load(&path).expect("reads"),
        Arc::new(stub.provider()),
    );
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
    assert!(sink.text.is_empty(), "nothing was answered");
    assert_eq!(replay.call_count(), 1);
}

#[tokio::test]
async fn only_declared_normalizations_may_differ() {
    let path = temp_path("normalize");
    let mut recorder = FixtureRecorder::new(
        "probe-normalize",
        "probe",
        "probe:p",
        "test-model",
        Some(limits()),
    );
    recorder.declare_normalization(
        "/clientRequestId",
        "id",
        "the loop mints a fresh request id",
    );
    recorder.record(
        RecordedRequestIn {
            method: "POST".to_string(),
            path: "/probe".to_string(),
            header_names: vec!["content-type".to_string()],
            body: ProbeEncoder.encode(&request("hello")),
        },
        RecordedResponseIn {
            status: 200,
            header_names: vec!["content-type".to_string()],
            body: ANSWER_STREAM.to_string(),
            framing: ResponseFraming::Sse,
            usage: Some(Usage::reported(120, 7)),
            failure: None,
            attempts: Some(1),
        },
    );
    recorder.finish(&path, &[SECRET]).expect("written");

    let replay = FixtureProvider::new(
        WireFixture::load(&path).expect("reads"),
        Arc::new(ProbeEncoder),
    );
    // Same prompt, different request id: exactly the one declared position moved.
    let mut second = request("hello");
    second.request_id = "request:second".to_string();
    let mut sink = RecordingSink::default();
    let outcome = replay
        .stream(second.clone(), &mut sink, CancelToken::new())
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
}

#[tokio::test]
async fn unknown_fields_are_ignored_and_the_version_is_enforced() {
    let base = serde_json::json!({
        "formatVersion": 1,
        "fixtureId": "openai-chat-basic",
        "providerProtocol": "openai_chat",
        "providerId": "openai:m",
        "modelId": "test-model",
        "limits": {"contextWindow": 131072, "maxOutputTokens": 8192},
        "exchanges": []
    });
    let mut tolerant = base.clone();
    tolerant["aFieldFromTheFuture"] = serde_json::json!({"nested": [1, 2, 3]});
    let parsed = WireFixture::from_json(&tolerant.to_string()).expect("unknown fields are ignored");
    assert_eq!(parsed.fixture_id, "openai-chat-basic");

    let mut future = base;
    future["formatVersion"] = serde_json::json!(99);
    let error = WireFixture::from_json(&future.to_string()).expect_err("a version it cannot read");
    match error {
        FixtureError::Version { found, supported } => {
            assert_eq!(found, 99);
            assert_eq!(supported, 1);
        }
        other => panic!("expected a version refusal, got {other:?}"),
    }
}

#[tokio::test]
async fn credentials_never_reach_the_fixture_file() {
    let path = temp_path("secrets");
    let stub = Stub::start(sse_reply(ANSWER_STREAM)).await;
    let provider = stub.provider();
    let mut sink = RecordingSink::default();
    provider
        .stream(request("hello"), &mut sink, CancelToken::new())
        .await
        .expect("live answer");
    let served = stub.only();
    assert!(
        served
            .header_names
            .iter()
            .any(|name| name == "authorization"),
        "the live request really did carry a credential header: {:?}",
        served.header_names
    );

    let mut body: serde_json::Value = serde_json::from_slice(&served.body).expect("json");
    body["api_key"] = serde_json::json!(SECRET);

    let mut recorder = FixtureRecorder::new(
        "openai-chat-secrets",
        "openai_chat",
        "openai:m",
        "test-model",
        Some(limits()),
    )
    .with_secret(SECRET);
    let mut leaked = ANSWER_STREAM.to_string();
    leaked.push_str(&format!("data: {{\"echo\":\"{SECRET}\"}}\n\n"));
    recorder.record(
        RecordedRequestIn {
            method: "POST".to_string(),
            path: served.path.clone(),
            header_names: served.header_names.clone(),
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
    stub.shutdown();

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

    // And a seam that would leak refuses to write at all.
    let mut leaky = FixtureRecorder::new(
        "openai-chat-leak",
        "openai_chat",
        "openai:m",
        "test-model",
        Some(limits()),
    );
    leaky.record(
        RecordedRequestIn {
            method: "POST".to_string(),
            path: "/v1/chat/completions".to_string(),
            header_names: vec!["content-type".to_string()],
            body: serde_json::json!({"model": "test-model", "note": SECRET}),
        },
        RecordedResponseIn {
            status: 200,
            header_names: vec![],
            body: "data: [DONE]\n\n".to_string(),
            framing: ResponseFraming::Sse,
            usage: None,
            failure: None,
            attempts: Some(1),
        },
    );
    let leak_path = temp_path("leak");
    let error = leaky
        .finish(&leak_path, &[SECRET])
        .expect_err("a fixture carrying a declared secret must not be written");
    assert!(
        matches!(error, FixtureError::SecretLeak { .. }),
        "{error:?}"
    );
    assert!(
        !leak_path.exists(),
        "nothing is written when the check fails"
    );
}

#[tokio::test]
async fn a_recorded_failure_replays_as_itself() {
    let path = temp_path("failure");
    let mut recorder = FixtureRecorder::new(
        "openai-chat-429",
        "openai_chat",
        "openai:m",
        "test-model",
        Some(limits()),
    );
    recorder.record(
        RecordedRequestIn {
            method: "POST".to_string(),
            path: "/v1/chat/completions".to_string(),
            header_names: vec!["content-type".to_string()],
            body: stub_encoder().encode_body(&request("hello")),
        },
        RecordedResponseIn {
            status: 429,
            header_names: vec!["retry-after".to_string()],
            body: "{\"error\":{\"message\":\"rate limited\"}}".to_string(),
            framing: ResponseFraming::Json,
            usage: None,
            failure: Some(RecordedFailure {
                class: ProviderErrorClass::RateLimited,
                stage: None,
                message: "HTTP 429: rate limited".to_string(),
            }),
            attempts: Some(2),
        },
    );
    recorder.finish(&path, &[SECRET]).expect("written");

    let replay = FixtureProvider::new(
        WireFixture::load(&path).expect("reads"),
        Arc::new(stub_encoder()),
    );
    let mut sink = RecordingSink::default();
    let error = replay
        .stream(request("hello"), &mut sink, CancelToken::new())
        .await
        .expect_err("a recorded failure is still a failure");
    assert_eq!(error.class, ProviderErrorClass::RateLimited);
    assert_eq!(error.attempts, 2);
    assert!(error.message.contains("rate limited"), "{}", error.message);
}

/// A provider that only exists to give the replay its encoder: no endpoint is ever
/// dialled, because the replay never calls `stream` on it.
fn stub_encoder() -> OpenAiCompatProvider {
    let config = OpenAiCompatConfig::new("http://127.0.0.1:1/v1", "test-model", limits());
    OpenAiCompatProvider::with_key(config, SECRET).expect("provider")
}
