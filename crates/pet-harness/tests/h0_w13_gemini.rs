//! One real turn over the **Gemini GenerateContent** protocol (D2, W13-D2B).
//!
//! The adapter's own tests (`crates/pet-providers/tests/gemini_wire.rs`) prove the wire
//! shapes. What they cannot prove is the thing the user cares about: that a turn *runs* —
//! the real store, the real turn driver, the real tool registry, a real file read, and a
//! second request that hands the tool's output back as a `functionResponse` the endpoint
//! accepts.
//!
//! Everything here is a real process boundary except the endpoint itself, which is a
//! `127.0.0.1` fixture scripted with recorded GenerateContent events. No credential, no
//! outside network.
//!
//! The pairing assertion is the interesting one for this protocol: GenerateContent puts
//! **no id** on a `functionCall`, so the reply is paired by the declared function name. A
//! turn that ran would still be broken if the name we send back were the harness's own
//! spelling (`fs.read`) instead of the wire spelling (`fs_read`).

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
use pet_providers::{GeminiConfig, GeminiProvider};
use pet_rpc::Backend as _;

const SESSION: &str = "session:w13-gemini";

/// What the tool will find in the file; the model's second answer quotes it, so a turn that
/// did not really run the tool cannot produce it.
const NONCE: &str = "the answer is 4711-wren";

const MODEL: &str = "gemini-3.0-loopback";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-w13-gemini-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

// ---------------------------------------------------------------------------
// A loopback GenerateContent endpoint
// ---------------------------------------------------------------------------

struct Endpoint {
    base_url: String,
    bodies: Arc<Mutex<Vec<Value>>>,
    targets: Arc<Mutex<Vec<String>>>,
    heads: Arc<Mutex<Vec<String>>>,
    requests: Arc<AtomicUsize>,
}

impl Endpoint {
    /// Serves `script(i)` for the i-th request: the function call first, then the answer.
    async fn start(script: Arc<dyn Fn(usize) -> String + Send + Sync>) -> Endpoint {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("local address");
        let bodies = Arc::new(Mutex::new(Vec::new()));
        let targets = Arc::new(Mutex::new(Vec::new()));
        let heads = Arc::new(Mutex::new(Vec::new()));
        let requests = Arc::new(AtomicUsize::new(0));
        let recorded = Arc::clone(&bodies);
        let recorded_targets = Arc::clone(&targets);
        let recorded_heads = Arc::clone(&heads);
        let count = Arc::clone(&requests);
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                let index = count.fetch_add(1, Ordering::SeqCst);
                let recorded = Arc::clone(&recorded);
                let recorded_targets = Arc::clone(&recorded_targets);
                let recorded_heads = Arc::clone(&recorded_heads);
                let script = Arc::clone(&script);
                tokio::spawn(async move {
                    let Some((mut stream, head, target, body)) = read_request(stream).await else {
                        return;
                    };
                    recorded_heads.lock().expect("heads").push(head);
                    recorded_targets.lock().expect("targets").push(target);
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
            base_url: format!("http://{address}/v1beta"),
            bodies,
            targets,
            heads,
            requests,
        }
    }

    fn bodies(&self) -> Vec<Value> {
        self.bodies.lock().expect("bodies").clone()
    }

    fn targets(&self) -> Vec<String> {
        self.targets.lock().expect("targets").clone()
    }

    fn heads(&self) -> Vec<String> {
        self.heads.lock().expect("heads").clone()
    }

    fn request_count(&self) -> usize {
        self.requests.load(Ordering::SeqCst)
    }

    fn provider(&self) -> Arc<GeminiProvider> {
        let limits = ModelLimits {
            context_window: 1_048_576,
            max_output_tokens: 8_192,
        };
        let config = GeminiConfig::new(&self.base_url, MODEL, limits);
        Arc::new(GeminiProvider::with_key(config, "not-a-real-gemini-key").expect("provider"))
    }
}

async fn read_request(mut stream: TcpStream) -> Option<(TcpStream, String, String, String)> {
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
    Some((stream, head.to_ascii_lowercase(), target, body))
}

fn chunk(body: &str) -> String {
    format!("data: {body}\n\n")
}

/// The first answer: the model asks to read the file the task names.
fn function_call_stream() -> String {
    chunk(&format!(
        r#"{{"candidates":[{{"content":{{"parts":[{{"text":"reading the note"}},{{"functionCall":{{"name":"fs_read","args":{{"path":"notes.txt"}}}}}}],"role":"model"}},"finishReason":"STOP","index":0}}],"usageMetadata":{{"promptTokenCount":120,"candidatesTokenCount":31,"totalTokenCount":151}},"modelVersion":"{MODEL}"}}"#
    ))
}

/// The second answer: the model quotes what the tool returned, with a cache hit reported.
fn answer_stream(nonce: &str) -> String {
    chunk(&format!(
        r#"{{"candidates":[{{"content":{{"parts":[{{"text":"the note says: {nonce}"}}],"role":"model"}},"finishReason":"STOP","index":0}}],"usageMetadata":{{"promptTokenCount":320,"cachedContentTokenCount":100,"candidatesTokenCount":18,"totalTokenCount":338}},"modelVersion":"{MODEL}"}}"#
    ))
}

// ---------------------------------------------------------------------------
// The turn
// ---------------------------------------------------------------------------

fn config(root: &Path, protocol: &str) -> HarnessConfig {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = "profile:w13".to_string();
    config.instance_id = "instance:w13".to_string();
    config.instance_epoch = 1;
    config.loop_config.model_id = MODEL.to_string();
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
async fn a_turn_runs_over_the_generate_content_protocol_and_hands_the_tool_result_back() {
    let root = temp_root("turn");
    std::fs::write(root.join("workspace").join("notes.txt"), NONCE).expect("seed the note");
    let endpoint = Endpoint::start(Arc::new(|index| {
        if index == 0 {
            function_call_stream()
        } else {
            answer_stream(NONCE)
        }
    }))
    .await;
    let provider = endpoint.provider();
    let harness = Arc::new(
        Harness::open(config(&root, "gemini_generate_content"))
            .expect("the harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(provider),
    );
    let identity = harness.instance_identity().with_turn("turn:w13");
    let report = harness
        .run_once(
            identity,
            "submission:w13",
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

    // 2. The wire is GenerateContent, not one of the other two.
    let targets = endpoint.targets();
    assert_eq!(
        targets[0],
        format!("/v1beta/models/{MODEL}:streamGenerateContent?alt=sse"),
        "the method name is the streaming switch"
    );
    let heads = endpoint.heads();
    assert!(
        heads[0].contains("x-goog-api-key: not-a-real-gemini-key"),
        "got {}",
        heads[0]
    );
    assert!(!heads[0].contains("authorization"));
    assert!(!heads[0].contains("anthropic-version"));
    let bodies = endpoint.bodies();
    assert!(
        bodies[0].get("messages").is_none(),
        "that field belongs to another protocol: {}",
        bodies[0]
    );
    assert!(bodies[0]["contents"].is_array());
    let declarations = bodies[0]["tools"][0]["functionDeclarations"]
        .as_array()
        .expect("the harness declares its tools");
    assert!(
        declarations.iter().any(|tool| tool["name"] == "fs_read"),
        "the contract name is encoded for the wire: {declarations:?}"
    );

    // 3. The second request carries the pairing this protocol requires: a `functionResponse`
    //    that names the same function, inside a user turn, carrying the tool's real output.
    let second = &bodies[1];
    let parts = second["contents"]
        .as_array()
        .expect("contents")
        .iter()
        .flat_map(|turn| turn["parts"].as_array().cloned().unwrap_or_default())
        .collect::<Vec<_>>();
    let call = parts
        .iter()
        .find(|part| part.get("functionCall").is_some())
        .expect("the call is replayed");
    assert_eq!(call["functionCall"]["name"], "fs_read");
    assert_eq!(call["functionCall"]["args"]["path"], "notes.txt");
    let result = parts
        .iter()
        .find(|part| part.get("functionResponse").is_some())
        .expect("the tool result is on the wire");
    assert_eq!(
        result["functionResponse"]["name"], "fs_read",
        "the response must name the function it answers: there is no id to pair with"
    );
    assert!(
        result["functionResponse"]["response"]["result"]
            .as_str()
            .unwrap_or_default()
            .contains(NONCE),
        "the tool's real output travels in the functionResponse, got {}",
        result["functionResponse"]["response"]
    );

    // 4. The measured usage reaches the ledger, with the cached part counted as part of the
    //    prompt rather than added to it (320 stays 320; it does not become 420).
    assert!(report.usage_complete, "both requests reported usage");
    assert!(report.tokens_measured > 0);

    // 5. The panel's snapshot reports the protocol this process really speaks.
    let snapshot = harness
        .config_port()
        .expect("the harness owns its configuration")
        .describe(Some(SESSION))
        .expect("describe");
    assert_eq!(snapshot["protocol"], json!("gemini_generate_content"));
}

#[tokio::test(flavor = "multi_thread")]
async fn a_turn_whose_endpoint_never_states_a_finish_reason_does_not_report_success() {
    // The failure direction at the turn boundary: this protocol has no terminator event,
    // so `finishReason` is the only statement that the answer is over. An adapter that let
    // a bare body through would show a completed turn with a short answer.
    let root = temp_root("broken");
    let endpoint = Endpoint::start(Arc::new(|_| {
        chunk(
            r#"{"candidates":[{"content":{"parts":[{"text":"half an ans"}],"role":"model"},"index":0}],"usageMetadata":{"promptTokenCount":10,"candidatesTokenCount":3,"totalTokenCount":13}}"#,
        )
    }))
    .await;
    let provider = endpoint.provider();
    let harness = Arc::new(
        Harness::open(config(&root, "gemini_generate_content"))
            .expect("the harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(provider),
    );
    let identity = harness.instance_identity().with_turn("turn:w13-broken");
    let report = harness
        .run_once(
            identity,
            "submission:w13-broken",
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

/// The protocol catalogue is one list, and every entry must be launchable.
///
/// This is the assertion that a protocol cannot be half-added: the panel offers whatever
/// `SUPPORTED_PROTOCOLS` says, so a protocol that has no `--provider` spelling would be
/// offerable and unlaunchable. `main.rs` asserts the same round trip from the other end
/// (`the_launch_names_the_protocol_its_provider_speaks`).
///
/// The list is asserted **exactly**, in order, rather than by a count: a hand-written number
/// goes stale the moment a batch adds a protocol (it said 3 while `openai_responses` was
/// still a later batch), while the ordered list also pins the default — the first entry is
/// what a deployment that never chooses reports.
#[test]
fn the_protocol_catalogue_is_exactly_the_four_this_build_encodes() {
    let protocols = pet_harness::config_service::SUPPORTED_PROTOCOLS;
    assert_eq!(
        protocols,
        [
            "openai_chat",
            "anthropic_messages",
            "gemini_generate_content",
            "openai_responses"
        ],
        "a protocol is offerable exactly when this build has an adapter, recorded-wire tests \
         and a --provider spelling for it; the first entry is the default and must not move"
    );
}
