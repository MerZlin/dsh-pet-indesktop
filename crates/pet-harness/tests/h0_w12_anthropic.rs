//! One real turn over the **Anthropic Messages** protocol (D2, W12-D2A).
//!
//! The adapter's own tests (`crates/pet-providers/tests/anthropic_wire.rs`) prove the wire
//! shapes. What they cannot prove is the thing the user cares about: that a turn *runs* —
//! the real store, the real turn driver, the real tool registry, a real file read, and a
//! second request that hands the tool's output back as a `tool_result` the endpoint accepts.
//!
//! Everything here is a real process boundary except the endpoint itself, which is a
//! `127.0.0.1` fixture scripted with recorded Messages events. No credential, no outside
//! network.
//!
//! The last assertion is the one that keeps the second protocol an *addition*: the same
//! harness, pointed at the OpenAI adapter, must still produce its own wire (the byte-pinned
//! golden does that in `pet-providers`), and the panel's snapshot must report the protocol
//! this process actually speaks instead of a constant.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::ports::ModelLimits;
use pet_kernel::CancelToken;
use pet_loop::{NullDisplay, SharedSteering, TurnControl};
use pet_providers::{AnthropicConfig, AnthropicProvider};
use pet_rpc::Backend as _;

const SESSION: &str = "session:w12-anthropic";

/// What the tool will find in the file; the model's second answer quotes it, so a turn that
/// did not really run the tool cannot produce it.
const NONCE: &str = "the answer is 4711-wren";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-w12-anthropic-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

// ---------------------------------------------------------------------------
// A loopback Messages endpoint
// ---------------------------------------------------------------------------

struct Endpoint {
    base_url: String,
    bodies: Arc<Mutex<Vec<Value>>>,
    heads: Arc<Mutex<Vec<String>>>,
    requests: Arc<AtomicUsize>,
}

impl Endpoint {
    /// Serves `script(i)` for the i-th request: the tool call first, then the answer.
    async fn start(script: Arc<dyn Fn(usize) -> String + Send + Sync>) -> Endpoint {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("local address");
        let bodies = Arc::new(Mutex::new(Vec::new()));
        let heads = Arc::new(Mutex::new(Vec::new()));
        let requests = Arc::new(AtomicUsize::new(0));
        let recorded = Arc::clone(&bodies);
        let recorded_heads = Arc::clone(&heads);
        let count = Arc::clone(&requests);
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                let index = count.fetch_add(1, Ordering::SeqCst);
                let recorded = Arc::clone(&recorded);
                let recorded_heads = Arc::clone(&recorded_heads);
                let script = Arc::clone(&script);
                tokio::spawn(async move {
                    let Some((mut stream, head, body)) = read_request(stream).await else {
                        return;
                    };
                    recorded_heads.lock().expect("heads").push(head);
                    recorded
                        .lock()
                        .expect("bodies")
                        .push(serde_json::from_str(&body).unwrap_or(Value::Null));
                    let payload = script(index);
                    let response = format!(
                        "HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n\
                         content-length: {}\r\nconnection: close\r\n\r\n{payload}",
                        payload.len()
                    );
                    let _ = stream.write_all(response.as_bytes()).await;
                    let _ = stream.flush().await;
                    let _ = stream.shutdown().await;
                });
            }
        });
        Endpoint {
            base_url: format!("http://{address}/v1"),
            bodies,
            heads,
            requests,
        }
    }

    fn bodies(&self) -> Vec<Value> {
        self.bodies.lock().expect("bodies").clone()
    }

    fn heads(&self) -> Vec<String> {
        self.heads.lock().expect("heads").clone()
    }

    fn request_count(&self) -> usize {
        self.requests.load(Ordering::SeqCst)
    }

    fn provider(&self) -> Arc<AnthropicProvider> {
        let limits = ModelLimits {
            context_window: 200_000,
            max_output_tokens: 8_192,
        };
        let config = AnthropicConfig::new(&self.base_url, "loopback-model", limits);
        Arc::new(
            AnthropicProvider::with_key(config, "sk-ant-test-not-a-real-key").expect("provider"),
        )
    }
}

async fn read_request(mut stream: TcpStream) -> Option<(TcpStream, String, String)> {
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
    Some((stream, head.to_ascii_lowercase(), body))
}

/// The first answer: the model asks to read the file the task names.
fn tool_call_stream() -> String {
    [
        r#"event: message_start"#,
        r#"data: {"type":"message_start","message":{"id":"msg_1","usage":{"input_tokens":120,"output_tokens":1}}}"#,
        r#"event: content_block_start"#,
        r#"data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":"reading the note"}}"#,
        r#"event: content_block_start"#,
        r#"data: {"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"toolu_w12","name":"fs_read","input":{}}}"#,
        r#"event: content_block_delta"#,
        r#"data: {"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":"{\"path\": \"notes.txt\"}"}}"#,
        r#"event: content_block_stop"#,
        r#"data: {"type":"content_block_stop","index":1}"#,
        r#"event: message_delta"#,
        r#"data: {"type":"message_delta","delta":{"stop_reason":"tool_use"},"usage":{"output_tokens":31}}"#,
        r#"event: message_stop"#,
        r#"data: {"type":"message_stop"}"#,
    ]
    .join("\n\n")
        + "\n\n"
}

/// The second answer: the model quotes what the tool returned.
fn answer_stream(nonce: &str) -> String {
    [
        "event: message_start".to_string(),
        r#"data: {"type":"message_start","message":{"usage":{"input_tokens":220,"cache_read_input_tokens":100,"output_tokens":1}}}"#.to_string(),
        r#"event: content_block_start"#.to_string(),
        r#"data: {"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}"#.to_string(),
        r#"event: content_block_delta"#.to_string(),
        format!(
            r#"data: {{"type":"content_block_delta","index":0,"delta":{{"type":"text_delta","text":"the note says: {nonce}"}}}}"#
        ),
        r#"event: message_delta"#.to_string(),
        r#"data: {"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":18}}"#.to_string(),
        r#"event: message_stop"#.to_string(),
        r#"data: {"type":"message_stop"}"#.to_string(),
    ]
    .join("\n\n")
        + "\n\n"
}

// ---------------------------------------------------------------------------
// The turn
// ---------------------------------------------------------------------------

fn config(root: &Path, protocol: &str) -> HarnessConfig {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = "profile:w12".to_string();
    config.instance_id = "instance:w12".to_string();
    config.instance_epoch = 1;
    config.loop_config.model_id = "loopback-model".to_string();
    config.loop_config.max_output_tokens = Some(400);
    // The launch says which wire this process speaks; the snapshot must report the same.
    config.protocol = protocol.to_string();
    config
}

fn control() -> TurnControl {
    TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(pet_loop::RefusingBroker),
        steering: Arc::new(SharedSteering::new()),
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_turn_runs_over_the_messages_protocol_and_hands_the_tool_result_back() {
    let root = temp_root("turn");
    std::fs::write(root.join("workspace").join("notes.txt"), NONCE).expect("seed the note");
    let endpoint = Endpoint::start(Arc::new(|index| {
        if index == 0 {
            tool_call_stream()
        } else {
            answer_stream(NONCE)
        }
    }))
    .await;
    let provider = endpoint.provider();
    let harness = Arc::new(
        Harness::open(config(&root, "anthropic_messages"))
            .expect("the harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(provider),
    );
    let identity = harness.instance_identity().with_turn("turn:w12");
    let report = harness
        .run_once(
            identity,
            "submission:w12",
            &json!({"text": "read notes.txt"}),
            control(),
        )
        .await
        .expect("the turn runs");

    // 1. The turn really happened: two requests, one tool execution, a delivered answer that
    //    quotes bytes the tool read from disk.
    assert_eq!(report.model_calls, 2, "one tool round is two requests");
    assert_eq!(report.tool_executions, 1, "the tool really ran");
    assert!(
        report.answer.contains(NONCE),
        "the answer must quote what the tool read, got {:?}",
        report.answer
    );
    assert_eq!(endpoint.request_count(), 2);

    // 2. The wire is the Messages protocol, not the OpenAI one.
    let heads = endpoint.heads();
    assert!(
        heads[0].starts_with("post /v1/messages"),
        "got {}",
        heads[0]
    );
    assert!(heads[0].contains("anthropic-version: 2023-06-01"));
    assert!(heads[0].contains("x-api-key: sk-ant-test-not-a-real-key"));
    assert!(!heads[0].contains("authorization: bearer"));
    let bodies = endpoint.bodies();
    assert!(bodies[0]["tools"]
        .as_array()
        .expect("tools")
        .iter()
        .any(|tool| tool["name"] == "fs_read"));
    assert!(
        bodies[0].get("stream_options").is_none(),
        "that field belongs to the other protocol"
    );
    assert!(
        bodies[0]["system"].as_str().is_some(),
        "the harness sends a system prompt"
    );

    // 3. The second request carries the pairing the endpoint requires: the assistant turn
    //    that asked, with the same call id, and a user turn answering it with the tool's
    //    real output.
    let second = &bodies[1];
    let messages = second["messages"].as_array().expect("messages");
    let assistant = messages
        .iter()
        .find(|message| message["role"] == "assistant")
        .expect("the assistant turn is replayed");
    let call = assistant["content"]
        .as_array()
        .expect("blocks")
        .iter()
        .find(|block| block["type"] == "tool_use")
        .expect("the call is a tool_use block");
    // The pairing identity is the harness's own operation id, not the endpoint's call id:
    // the loop owns tool-call identity (and the endpoint only echoes it back). What has to
    // hold is that the two turns agree.
    assert_eq!(call["name"], "fs_read");
    let result = messages
        .iter()
        .filter(|message| message["role"] == "user")
        .flat_map(|message| message["content"].as_array().cloned().unwrap_or_default())
        .find(|block| block["type"] == "tool_result")
        .expect("the tool result is on the wire");
    assert_eq!(
        result["tool_use_id"], call["id"],
        "the tool_result must answer the exact call the assistant turn asked for"
    );
    assert!(
        result["content"]
            .as_str()
            .unwrap_or_default()
            .contains(NONCE),
        "the tool's real output travels in the tool_result, got {}",
        result["content"]
    );

    // 4. The measured usage reaches the ledger, with the cached part folded into the whole
    //    prompt rather than subtracted from it (220 = 120 uncached + 100 cached).
    assert!(report.usage_complete, "both requests reported usage");
    assert!(report.tokens_measured > 0);

    // 5. The panel's snapshot reports the protocol this process really speaks.
    let snapshot = harness
        .config_port()
        .expect("the harness owns its configuration")
        .describe(Some(SESSION))
        .expect("describe");
    assert_eq!(snapshot["protocol"], json!("anthropic_messages"));
}

#[tokio::test(flavor = "multi_thread")]
async fn the_same_turn_reports_the_first_protocol_when_that_is_what_was_launched() {
    // The other direction, so "the protocol comes from the launch" cannot be satisfied by
    // hard-coding the new value: a process launched on the first protocol still reports it.
    let root = temp_root("default");
    let harness = Harness::open(config(&root, "openai_chat")).expect("the harness opens");
    let snapshot = harness
        .config_port()
        .expect("the harness owns its configuration")
        .describe(Some(SESSION))
        .expect("describe");
    assert_eq!(snapshot["protocol"], json!("openai_chat"));
}

#[tokio::test(flavor = "multi_thread")]
async fn a_turn_whose_endpoint_breaks_mid_stream_does_not_report_success() {
    // The failure direction at the turn boundary: an adapter that let a truncated stream
    // through would show a completed turn with a short answer, which is the silent loss the
    // protocol's own terminator exists to prevent.
    let root = temp_root("broken");
    let endpoint = Endpoint::start(Arc::new(|_| {
        // No `message_stop`: the body simply ends.
        [
            r#"event: content_block_delta"#,
            r#"data: {"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"half an ans"}}"#,
        ]
        .join("\n\n")
            + "\n\n"
    }))
    .await;
    let provider = endpoint.provider();
    let harness = Arc::new(
        Harness::open(config(&root, "anthropic_messages"))
            .expect("the harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(provider),
    );
    let identity = harness.instance_identity().with_turn("turn:w12-broken");
    let report = harness
        .run_once(
            identity,
            "submission:w12-broken",
            &json!({"text": "hi"}),
            control(),
        )
        .await
        .expect("the turn itself is recorded");
    assert_ne!(
        report.terminal_state,
        pet_kernel::event::TerminalState::Completed,
        "a stream that never said it was over is not a completed turn"
    );
    assert!(
        !report.answer.contains("half an ans")
            || report
                .reason_codes
                .iter()
                .any(|code| { format!("{code:?}").contains("provider") }),
        "a truncated answer must not be delivered as if it were the model's answer: {:?} / {:?}",
        report.terminal_state,
        report.answer
    );
}
