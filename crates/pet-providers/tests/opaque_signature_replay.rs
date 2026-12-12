//! The cross-vendor signature chain (P1-22), at the provider boundary.
//!
//! `Block::OpaqueSignature` had a schema and no producer: every adapter decoded the
//! thinking *text* and dropped the **signature** the endpoint minted beside it, so a tool
//! continuation either went out without the block the endpoint requires or could only be
//! written by inventing one. These tests are the chain end to end, against a real loopback
//! socket:
//!
//! * a mock response that carries a signature becomes a `Block::OpaqueSignature` whose
//!   digest is the digest of the exact bytes and whose scope is the provider that minted it;
//! * the **next** request to that same provider carries the block back, byte for byte,
//!   beside the thinking text it signs;
//! * a request to another provider scope — the other model of the same vendor, and the other
//!   vendor entirely — replays nothing and *states why*, because
//!   `replayPolicy: never_replay_across_provider` is a decision a report has to be able to
//!   quote;
//! * a response that carries no signature records nothing: absent stays absent.

use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use pet_kernel::cancel::CancelToken;
use pet_kernel::canonical::sha256_digest;
use pet_kernel::ports::{
    CapabilityState, ChatMessage, FinishReason, ModelLimits, Provider, ProviderRequest,
    RecordingSink, Role, ToolDeclaration, WireToolCall,
};
use pet_providers::anthropic::{AnthropicConfig, AnthropicProvider};
use pet_providers::gemini::{GeminiConfig, GeminiProvider};
use pet_providers::replay::{ReplayStore, REPLAY_POLICY_NEVER_ACROSS_PROVIDER};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

// ---------------------------------------------------------------------------
// A real loopback endpoint
// ---------------------------------------------------------------------------

#[derive(Clone, Debug)]
struct Captured {
    body: String,
}

impl Captured {
    fn json(&self) -> serde_json::Value {
        serde_json::from_str(&self.body).unwrap_or(serde_json::Value::Null)
    }
}

#[derive(Clone)]
enum Reply {
    Sse(&'static str),
    Json(&'static str),
}

type Router = Arc<dyn Fn(&Captured, usize) -> Reply + Send + Sync>;

struct Endpoint {
    base_url: String,
    captured: Arc<Mutex<Vec<Captured>>>,
}

impl Endpoint {
    async fn script(script: Vec<Reply>) -> Endpoint {
        let script = Arc::new(Mutex::new(script));
        Endpoint::router(Arc::new(move |_, _| {
            let mut script = script.lock().expect("script");
            if script.is_empty() {
                Reply::Json("{}")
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
                            respond(stream, "text/event-stream", body).await;
                        }
                        Reply::Json(body) => {
                            respond(stream, "application/json", body).await;
                        }
                    }
                });
            }
        });
        Endpoint {
            base_url: format!("http://{address}"),
            captured,
        }
    }

    fn captured(&self) -> Vec<Captured> {
        self.captured.lock().expect("captured").clone()
    }

    /// The versioned API root the Messages adapter expects (`{base}/v1` → `{base}/v1/messages`).
    fn anthropic_base(&self) -> String {
        format!("{}/v1", self.base_url)
    }

    /// The versioned API root the GenerateContent adapter expects.
    fn gemini_base(&self) -> String {
        format!("{}/v1beta", self.base_url)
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
    Some((stream, Captured { body }))
}

async fn respond(mut stream: TcpStream, content_type: &str, body: &str) {
    let response = format!(
        "HTTP/1.1 200 OK\r\ncontent-type: {content_type}\r\ncontent-length: {}\r\n\r\n{body}",
        body.len()
    );
    let _ = stream.write_all(response.as_bytes()).await;
    let _ = stream.flush().await;
    let _ = stream.shutdown().await;
}

// ---------------------------------------------------------------------------
// The adapters under test
// ---------------------------------------------------------------------------

const LIMITS: ModelLimits = ModelLimits {
    context_window: 200_000,
    max_output_tokens: 8_192,
};

fn anthropic_provider(base_url: &str, model: &str) -> AnthropicProvider {
    AnthropicProvider::with_key(
        AnthropicConfig::new(base_url, model, LIMITS),
        "sk-ant-test-not-a-real-key",
    )
    .expect("provider")
}

fn gemini_provider(base_url: &str, model: &str) -> GeminiProvider {
    GeminiProvider::with_key(
        GeminiConfig::new(base_url, model, LIMITS).with_streaming(CapabilityState::Unsupported),
        "gemini-test-not-a-real-key",
    )
    .expect("provider")
}

fn tool_read() -> ToolDeclaration {
    ToolDeclaration {
        name: "fs.read".to_string(),
        description: "read a file".to_string(),
        parameters: serde_json::json!({"type": "object"}),
    }
}

fn first_request(tools: bool) -> ProviderRequest {
    ProviderRequest {
        request_id: "request:r1".to_string(),
        provider_id: "anthropic:loopback-model".to_string(),
        model_id: "loopback-model".to_string(),
        messages: vec![ChatMessage::new(Role::User, "read the notes")],
        tools: if tools { vec![tool_read()] } else { Vec::new() },
        max_tokens: 256,
        reasoning_enabled: true,
        attempts_remaining: u32::MAX,
        deadline_ms: None,
    }
}

/// The continuation a turn sends after a tool call: the assistant's own call, then its
/// result. This is the request that must carry the signature back.
fn continuation(model: &str) -> ProviderRequest {
    ProviderRequest {
        request_id: "request:r2".to_string(),
        provider_id: format!("anthropic:{model}"),
        model_id: model.to_string(),
        messages: vec![
            ChatMessage::new(Role::User, "read the notes"),
            ChatMessage::new(Role::Assistant, "")
                .with_reasoning("let me think")
                .with_tool_calls(vec![WireToolCall {
                    id: "toolu_01".to_string(),
                    name: "fs.read".to_string(),
                    arguments: "{\"path\":\"notes.txt\"}".to_string(),
                }]),
            ChatMessage::new(Role::Tool, "the file's contents").answering("toolu_01"),
        ],
        tools: vec![tool_read()],
        max_tokens: 256,
        reasoning_enabled: true,
        attempts_remaining: u32::MAX,
        deadline_ms: None,
    }
}

async fn run_anthropic(
    provider: &AnthropicProvider,
    request: ProviderRequest,
) -> pet_kernel::ports::ProviderOutcome {
    let mut sink = RecordingSink::default();
    provider
        .stream(request, &mut sink, CancelToken::new())
        .await
        .expect("the loopback answer is complete")
}

// ---------------------------------------------------------------------------
// Recorded wire shapes
// ---------------------------------------------------------------------------

/// A thinking answer that asks for a tool, with the signature split over two deltas.
///
/// The split is deliberate: the protocol may fragment one signature, and a replay of half a
/// signature is a signature the endpoint never minted.
const TOOL_ANSWER_WITH_SIGNATURE: &str = "\
event: message_start\n\
data: {\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":10,\"output_tokens\":1}}}\n\
\n\
event: content_block_start\n\
data: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"thinking\",\"thinking\":\"\"}}\n\
\n\
event: content_block_delta\n\
data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"let me \"}}\n\
\n\
event: content_block_delta\n\
data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"think\"}}\n\
\n\
event: content_block_delta\n\
data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"signature_delta\",\"signature\":\"sig-abc\"}}\n\
\n\
event: content_block_delta\n\
data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"signature_delta\",\"signature\":\"-123\"}}\n\
\n\
event: content_block_stop\n\
data: {\"type\":\"content_block_stop\",\"index\":0}\n\
\n\
event: content_block_start\n\
data: {\"type\":\"content_block_start\",\"index\":1,\"content_block\":{\"type\":\"tool_use\",\"id\":\"toolu_01\",\"name\":\"fs_read\",\"input\":{}}}\n\
\n\
event: content_block_delta\n\
data: {\"type\":\"content_block_delta\",\"index\":1,\"delta\":{\"type\":\"input_json_delta\",\"partial_json\":\"{\\\"path\\\":\\\"notes.txt\\\"}\"}}\n\
\n\
event: content_block_stop\n\
data: {\"type\":\"content_block_stop\",\"index\":1}\n\
\n\
event: message_delta\n\
data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"tool_use\"},\"usage\":{\"output_tokens\":20}}\n\
\n\
event: message_stop\n\
data: {\"type\":\"message_stop\"}\n";

/// The same answer with the signature removed: the endpoint explained its reasoning and
/// minted nothing. `absent` must stay absent.
const TOOL_ANSWER_WITHOUT_SIGNATURE: &str = "\
event: message_start\n\
data: {\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":10,\"output_tokens\":1}}}\n\
\n\
event: content_block_start\n\
data: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"thinking\",\"thinking\":\"\"}}\n\
\n\
event: content_block_delta\n\
data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"thinking_delta\",\"thinking\":\"let me think\"}}\n\
\n\
event: content_block_start\n\
data: {\"type\":\"content_block_start\",\"index\":1,\"content_block\":{\"type\":\"tool_use\",\"id\":\"toolu_01\",\"name\":\"fs_read\",\"input\":{}}}\n\
\n\
event: content_block_delta\n\
data: {\"type\":\"content_block_delta\",\"index\":1,\"delta\":{\"type\":\"input_json_delta\",\"partial_json\":\"{\\\"path\\\":\\\"notes.txt\\\"}\"}}\n\
\n\
event: message_delta\n\
data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"tool_use\"},\"usage\":{\"output_tokens\":20}}\n\
\n\
event: message_stop\n\
data: {\"type\":\"message_stop\"}\n";

/// A plain text answer, used as the second round's reply.
const TEXT_ANSWER: &str = "\
event: message_start\n\
data: {\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":30,\"output_tokens\":1}}}\n\
\n\
event: content_block_start\n\
data: {\"type\":\"content_block_start\",\"index\":0,\"content_block\":{\"type\":\"text\",\"text\":\"\"}}\n\
\n\
event: content_block_delta\n\
data: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"done\"}}\n\
\n\
event: message_delta\n\
data: {\"type\":\"message_delta\",\"delta\":{\"stop_reason\":\"end_turn\"},\"usage\":{\"output_tokens\":5}}\n\
\n\
event: message_stop\n\
data: {\"type\":\"message_stop\"}\n";

/// A GenerateContent whole answer: a thought part, then a signed `functionCall` part.
const GEMINI_TOOL_ANSWER: &str = r#"{
  "candidates": [
    {
      "content": {
        "role": "model",
        "parts": [
          {"text": "let me think", "thought": true},
          {"functionCall": {"name": "fs_read", "args": {"path": "notes.txt"}}, "thoughtSignature": "gsig-777"}
        ]
      },
      "finishReason": "STOP"
    }
  ],
  "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 4, "thoughtsTokenCount": 6}
}"#;

// ---------------------------------------------------------------------------
// P1-22 ①: the producer, and the replay that needs it
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_signature_is_recorded_with_its_scope_and_handed_back_on_the_next_request() {
    let endpoint = Endpoint::script(vec![
        Reply::Sse(TOOL_ANSWER_WITH_SIGNATURE),
        Reply::Sse(TEXT_ANSWER),
    ])
    .await;
    let provider = Arc::new(anthropic_provider(
        &endpoint.anthropic_base(),
        "loopback-model",
    ));

    let outcome = run_anthropic(&provider, first_request(true)).await;
    assert_eq!(outcome.finish_reason, FinishReason::ToolUse);
    assert_eq!(outcome.reasoning, "let me think");

    // ① The producer: the signature became a record, with the facts the schema requires.
    let blocks = provider.opaque_signature_blocks();
    assert_eq!(blocks.len(), 1, "one signature arrived, one record exists");
    match &blocks[0] {
        pet_kernel::Block::OpaqueSignature {
            opaque_ref,
            opaque_digest,
            portable,
            provider_scope,
            replay_policy,
        } => {
            assert!(!portable, "vendor-private bytes are not portable");
            assert_eq!(provider_scope.provider_id, "anthropic:loopback-model");
            assert_eq!(provider_scope.model_id, "loopback-model");
            assert_eq!(replay_policy, REPLAY_POLICY_NEVER_ACROSS_PROVIDER);
            // The digest is over the exact bytes the endpoint sent — fragments joined, not
            // one fragment and not a re-encoding.
            assert_eq!(opaque_digest, &sha256_digest(b"sig-abc-123"));
            assert_eq!(opaque_ref.digest, *opaque_digest);
            assert_eq!(opaque_ref.total_bytes, "sig-abc-123".len() as u64);
        }
        other => panic!("a signature is an opaque block, got {other:?}"),
    }

    // ③ The next request, same vendor and same model, carries it back verbatim, beside the
    // thinking text it signs and before the call it explains.
    let _ = run_anthropic(&provider, continuation("loopback-model")).await;
    let sent = endpoint.captured();
    assert_eq!(sent.len(), 2, "one request per round");
    let body = sent[1].json();
    let content = &body["messages"][1]["content"];
    assert!(
        content.is_array(),
        "the replayed block forces the array form"
    );
    assert_eq!(
        content[0],
        serde_json::json!({
            "type": "thinking",
            "thinking": "let me think",
            "signature": "sig-abc-123",
        }),
        "the block goes back exactly as it was minted, text and signature joined: {body}"
    );
    assert_eq!(content[1]["type"], "tool_use");
    assert!(
        provider.withheld_signatures().is_empty(),
        "the owning scope replays: nothing is withheld"
    );
}

#[tokio::test]
async fn a_response_without_a_signature_records_nothing_and_replays_nothing() {
    let endpoint = Endpoint::script(vec![
        Reply::Sse(TOOL_ANSWER_WITHOUT_SIGNATURE),
        Reply::Sse(TEXT_ANSWER),
    ])
    .await;
    let provider = Arc::new(anthropic_provider(
        &endpoint.anthropic_base(),
        "loopback-model",
    ));

    let outcome = run_anthropic(&provider, first_request(true)).await;
    assert_eq!(outcome.reasoning, "let me think");
    assert!(
        provider.opaque_signature_blocks().is_empty(),
        "no signature arrived, so no record is invented"
    );

    let _ = run_anthropic(&provider, continuation("loopback-model")).await;
    let body = endpoint.captured()[1].json();
    let content = &body["messages"][1]["content"];
    let types: Vec<&str> = content
        .as_array()
        .map(|blocks| blocks.iter().filter_map(|b| b["type"].as_str()).collect())
        .unwrap_or_default();
    assert_eq!(types, vec!["tool_use"], "absent stays absent: {body}");
    assert!(provider.withheld_signatures().is_empty());
}

// ---------------------------------------------------------------------------
// P1-22 ③: the cross-vendor refusal
// ---------------------------------------------------------------------------

#[tokio::test]
async fn another_model_of_the_same_vendor_does_not_receive_the_signature() {
    let endpoint = Endpoint::script(vec![Reply::Sse(TOOL_ANSWER_WITH_SIGNATURE)]).await;
    let shared = Arc::new(ReplayStore::new());
    let minting = anthropic_provider(&endpoint.anthropic_base(), "loopback-model")
        .with_shared_replay(Arc::clone(&shared));
    let _ = run_anthropic(&minting, first_request(true)).await;
    assert_eq!(minting.opaque_signature_blocks().len(), 1);

    // A second provider on the same store and a different model: the same vendor, a
    // different scope. The policy is about the scope, not about the vendor's name.
    let other = anthropic_provider(&endpoint.anthropic_base(), "other-model")
        .with_shared_replay(Arc::clone(&shared));
    let body =
        pet_providers::anthropic::request_body_for_test(&other, &continuation("other-model"))
            .expect("the continuation is expressible");
    let content = &body["messages"][1]["content"];
    let types: Vec<&str> = content
        .as_array()
        .map(|blocks| blocks.iter().filter_map(|b| b["type"].as_str()).collect())
        .unwrap_or_default();
    assert_eq!(types, vec!["tool_use"], "nothing is replayed: {body}");

    let withheld = other.withheld_signatures();
    assert_eq!(withheld.len(), 1);
    let reason = withheld[0].reason();
    assert!(reason.contains("anthropic:loopback-model"), "{reason}");
    assert!(reason.contains("anthropic:other-model"), "{reason}");
    assert!(
        reason.contains(REPLAY_POLICY_NEVER_ACROSS_PROVIDER),
        "{reason}"
    );
}

#[tokio::test]
async fn another_vendor_does_not_receive_the_signature_and_says_why() {
    let endpoint = Endpoint::script(vec![Reply::Sse(TOOL_ANSWER_WITH_SIGNATURE)]).await;
    let shared = Arc::new(ReplayStore::new());
    let anthropic = anthropic_provider(&endpoint.anthropic_base(), "loopback-model")
        .with_shared_replay(Arc::clone(&shared));
    let _ = run_anthropic(&anthropic, first_request(true)).await;

    // The other vendor, sharing the store: this is the turn that switched provider after a
    // thinking answer, and the signature it may not carry.
    let gemini = gemini_provider(&endpoint.gemini_base(), "gemini-3.0-flash")
        .with_shared_replay(Arc::clone(&shared));
    let mut request = continuation("gemini-3.0-flash");
    request.provider_id = "gemini:gemini-3.0-flash".to_string();
    let body = pet_providers::gemini::request_body_for_test(&gemini, &request)
        .expect("the continuation is expressible");
    let model_turn = &body["contents"][1];
    assert_eq!(model_turn["role"], "model");
    assert_eq!(
        model_turn["parts"][0]["thoughtSignature"],
        serde_json::Value::Null,
        "the bytes stay with the vendor that minted them: {body}"
    );

    let withheld = gemini.withheld_signatures();
    assert!(!withheld.is_empty(), "the refusal is a recorded fact");
    let reason = withheld[0].reason();
    assert!(reason.contains("anthropic:loopback-model"), "{reason}");
    assert!(reason.contains("gemini:gemini-3.0-flash"), "{reason}");
    assert!(
        reason.contains(REPLAY_POLICY_NEVER_ACROSS_PROVIDER),
        "{reason}"
    );
}

// ---------------------------------------------------------------------------
// P1-22 ①/③ on the second vendor that actually signs: GenerateContent
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_gemini_thought_signature_rides_back_on_the_call_part_it_came_with() {
    let endpoint = Endpoint::script(vec![Reply::Json(GEMINI_TOOL_ANSWER)]).await;
    let provider = gemini_provider(&endpoint.gemini_base(), "gemini-3.0-flash");

    let mut request = first_request(true);
    request.provider_id = "gemini:gemini-3.0-flash".to_string();
    request.model_id = "gemini-3.0-flash".to_string();
    let mut sink = RecordingSink::default();
    let outcome = provider
        .stream(request, &mut sink, CancelToken::new())
        .await
        .expect("the whole answer is complete");
    assert_eq!(outcome.finish_reason, FinishReason::ToolUse);
    assert_eq!(outcome.reasoning, "let me think");

    let blocks = provider.opaque_signature_blocks();
    assert_eq!(blocks.len(), 1);
    match &blocks[0] {
        pet_kernel::Block::OpaqueSignature {
            opaque_digest,
            portable,
            provider_scope,
            replay_policy,
            ..
        } => {
            assert!(!portable);
            assert_eq!(provider_scope.provider_id, "gemini:gemini-3.0-flash");
            assert_eq!(provider_scope.model_id, "gemini-3.0-flash");
            assert_eq!(replay_policy, REPLAY_POLICY_NEVER_ACROSS_PROVIDER);
            assert_eq!(opaque_digest, &sha256_digest(b"gsig-777"));
        }
        other => panic!("a signature is an opaque block, got {other:?}"),
    }

    let mut next = continuation("gemini-3.0-flash");
    next.provider_id = "gemini:gemini-3.0-flash".to_string();
    let body = pet_providers::gemini::request_body_for_test(&provider, &next)
        .expect("the continuation is expressible");
    assert_eq!(
        body["contents"][1]["parts"][0]["thoughtSignature"],
        serde_json::json!("gsig-777"),
        "the signature goes back on the part it was minted with: {body}"
    );
    assert_eq!(
        body["contents"][1]["parts"][0]["functionCall"]["name"],
        "fs_read"
    );
}
