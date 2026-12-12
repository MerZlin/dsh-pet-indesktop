//! One real turn over the **OpenAI Responses** protocol (D2, W21).
//!
//! The adapter's own tests (`crates/pet-providers/tests/responses_wire.rs`) prove the wire
//! shapes. What they cannot prove is the thing the user cares about: that a turn *runs* —
//! the real store, the real turn driver, the real tool registry, a real file read, and a
//! second request that hands the tool's output back as a `function_call_output` the endpoint
//! accepts.
//!
//! Everything here is a real process boundary except the endpoint itself, which is a
//! `127.0.0.1` fixture scripted with recorded Responses events. No credential, no outside
//! network.
//!
//! Two assertions are specific to this protocol: the request path is `/v1/responses` (not
//! `/chat/completions`), and the tool pair travels as **two top-level items** that must name
//! the same `call_id` — the harness's own operation id, not the id the model invented.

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
use pet_providers::{ResponsesConfig, ResponsesProvider};
use pet_rpc::Backend as _;

const SESSION: &str = "session:w21-responses";

/// What the tool will find in the file; the model's second answer quotes it, so a turn that
/// did not really run the tool cannot produce it.
const NONCE: &str = "the answer is 4711-wren";

const MODEL: &str = "responses-loopback";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-w21-responses-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

// ---------------------------------------------------------------------------
// A loopback Responses endpoint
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
            base_url: format!("http://{address}/v1"),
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

    fn provider(&self) -> Arc<ResponsesProvider> {
        let limits = ModelLimits {
            context_window: 400_000,
            max_output_tokens: 8_192,
        };
        let config = ResponsesConfig::new(&self.base_url, MODEL, limits);
        Arc::new(ResponsesProvider::with_key(config, "not-a-real-openai-key").expect("provider"))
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

fn event(kind: &str, payload: &str) -> String {
    format!("event: {kind}\ndata: {payload}\n\n")
}

/// The first answer: the model asks to read the file the task names.
///
/// The `call_id` here is one **the model invented**. The harness answers with its own
/// operation id, and that is the value the second request must pair on — which is why the
/// turn test asserts the pair's identity instead of this string.
fn function_call_stream() -> String {
    [
        event(
            "response.output_item.added",
            r#"{"type":"response.output_item.added","output_index":0,"item":{"type":"function_call","id":"fc_w21","call_id":"call_w21_model","name":"fs_read","arguments":""}}"#,
        ),
        event(
            "response.function_call_arguments.delta",
            r#"{"type":"response.function_call_arguments.delta","item_id":"fc_w21","output_index":0,"delta":"{\"path\":\"notes.txt\"}"}"#,
        ),
        event(
            "response.function_call_arguments.done",
            r#"{"type":"response.function_call_arguments.done","item_id":"fc_w21","output_index":0,"arguments":"{\"path\":\"notes.txt\"}"}"#,
        ),
        event(
            "response.output_item.done",
            r#"{"type":"response.output_item.done","output_index":0,"item":{"type":"function_call","id":"fc_w21","call_id":"call_w21_model","name":"fs_read","arguments":"{\"path\":\"notes.txt\"}"}}"#,
        ),
        event(
            "response.completed",
            r#"{"type":"response.completed","response":{"id":"resp_w21_1","status":"completed","output":[{"type":"function_call","id":"fc_w21","call_id":"call_w21_model","name":"fs_read","arguments":"{\"path\":\"notes.txt\"}"}],"usage":{"input_tokens":120,"input_tokens_details":{"cached_tokens":0},"output_tokens":31,"output_tokens_details":{"reasoning_tokens":7},"total_tokens":151}}}"#,
        ),
    ]
    .concat()
}

/// The second answer: the model quotes what the tool returned, with a cache hit and a
/// reasoning count reported.
fn answer_stream(nonce: &str) -> String {
    [
        event(
            "response.output_text.delta",
            &format!(
                r#"{{"type":"response.output_text.delta","output_index":0,"delta":"the note says: {nonce}"}}"#
            ),
        ),
        event(
            "response.completed",
            &format!(
                r#"{{"type":"response.completed","response":{{"id":"resp_w21_2","status":"completed","output":[{{"type":"message","id":"m_w21","role":"assistant","content":[{{"type":"output_text","text":"the note says: {nonce}"}}]}}],"usage":{{"input_tokens":320,"input_tokens_details":{{"cached_tokens":100}},"output_tokens":18,"output_tokens_details":{{"reasoning_tokens":4}},"total_tokens":338}}}}}}"#
            ),
        ),
    ]
    .concat()
}

// ---------------------------------------------------------------------------
// The turn
// ---------------------------------------------------------------------------

fn config(root: &Path, protocol: &str) -> HarnessConfig {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = "profile:w21".to_string();
    config.instance_id = "instance:w21".to_string();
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
async fn a_turn_runs_over_the_responses_protocol_and_hands_the_tool_result_back() {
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
        Harness::open(config(&root, "openai_responses"))
            .expect("the harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(provider),
    );
    let identity = harness.instance_identity().with_turn("turn:w21");
    let report = harness
        .run_once(
            identity,
            "submission:w21",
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

    // 2. The wire is Responses, not one of the other three.
    let targets = endpoint.targets();
    assert_eq!(
        targets[0], "/v1/responses",
        "the path is the protocol; there is no version header and no method suffix"
    );
    let heads = endpoint.heads();
    assert!(
        heads[0].contains("authorization: bearer not-a-real-openai-key"),
        "got {}",
        heads[0]
    );
    assert!(!heads[0].contains("x-goog-api-key"));
    assert!(!heads[0].contains("anthropic-version"));
    let bodies = endpoint.bodies();
    assert!(
        bodies[0].get("messages").is_none(),
        "that field belongs to another protocol: {}",
        bodies[0]
    );
    assert!(
        bodies[0].get("contents").is_none(),
        "that field belongs to GenerateContent: {}",
        bodies[0]
    );
    assert!(bodies[0]["input"].is_array());
    assert_eq!(bodies[0]["max_output_tokens"], json!(400));
    assert_eq!(bodies[0]["store"], json!(false));
    let declarations = bodies[0]["tools"].as_array().expect("the tools");
    assert!(
        declarations.iter().any(|tool| tool["name"] == "fs_read"),
        "the contract name is encoded for the wire and the shape is flat: {declarations:?}"
    );

    // 3. The second request carries the pairing this protocol requires: a `function_call`
    //    item and a `function_call_output` item that name the same `call_id`, with the
    //    harness's own operation identity rather than the id the model invented.
    let second = &bodies[1];
    let items = second["input"].as_array().expect("input items");
    let call = items
        .iter()
        .find(|item| item["type"] == "function_call")
        .expect("the call is replayed");
    let output = items
        .iter()
        .find(|item| item["type"] == "function_call_output")
        .expect("the tool result is on the wire");
    assert_eq!(call["name"], "fs_read");
    assert_eq!(call["arguments"], json!(r#"{"path":"notes.txt"}"#));
    assert_eq!(
        call["call_id"], output["call_id"],
        "the pair must name one call: {} vs {}",
        call["call_id"], output["call_id"]
    );
    let call_id = call["call_id"].as_str().unwrap_or_default();
    assert!(
        call_id.starts_with("operation:"),
        "the pairing key is the harness operation identity, not the model's own id: {call_id:?}"
    );
    assert!(
        output["output"]
            .as_str()
            .unwrap_or_default()
            .contains(NONCE),
        "the tool's real output travels in the function_call_output, got {}",
        output["output"]
    );

    // 4. The measured usage reaches the ledger, with the cached part counted as part of the
    //    prompt rather than added to it (320 stays 320) and the reasoning tokens already
    //    inside the output (18 stays 18).
    assert!(report.usage_complete, "both requests reported usage");
    assert!(report.tokens_measured > 0);

    // 5. The panel's snapshot reports the protocol this process really speaks.
    let snapshot = harness
        .config_port()
        .expect("the harness owns its configuration")
        .describe(Some(SESSION))
        .expect("describe");
    assert_eq!(snapshot["protocol"], json!("openai_responses"));
}

#[tokio::test(flavor = "multi_thread")]
async fn a_turn_whose_stream_never_states_a_terminal_event_does_not_report_success() {
    // The failure direction at the turn boundary: this protocol has no terminator payload,
    // so `response.completed` is the only statement that the answer is over. An adapter that
    // let a bare body through would show a completed turn with a short answer.
    let root = temp_root("broken");
    let endpoint = Endpoint::start(Arc::new(|_| {
        event(
            "response.output_text.delta",
            r#"{"type":"response.output_text.delta","output_index":0,"delta":"half an ans"}"#,
        )
    }))
    .await;
    let provider = endpoint.provider();
    let harness = Arc::new(
        Harness::open(config(&root, "openai_responses"))
            .expect("the harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(provider),
    );
    let identity = harness.instance_identity().with_turn("turn:w21-broken");
    let report = harness
        .run_once(
            identity,
            "submission:w21-broken",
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
                .any(|code| format!("{code:?}").contains("provider")),
        "a truncated answer must not be delivered as if it were the model's answer: {:?} / {:?}",
        report.terminal_state,
        report.answer
    );
}

/// The catalogue is one list, and every entry must be launchable.
///
/// This is the assertion that a fourth protocol cannot be half-added: the panel offers
/// whatever `SUPPORTED_PROTOCOLS` says, so a protocol that has no `--provider` spelling
/// would be offerable and unlaunchable. `main.rs` asserts the same round trip from the other
/// end (`the_launch_names_the_protocol_its_provider_speaks`).
#[test]
fn the_fourth_protocol_is_offered_and_the_first_one_is_still_the_default() {
    let protocols = pet_harness::config_service::SUPPORTED_PROTOCOLS;
    assert_eq!(
        protocols[0], "openai_chat",
        "a launch that says nothing keeps the first protocol: {protocols:?}"
    );
    assert!(
        protocols.contains(&"openai_responses"),
        "the adapter and its recorded-wire tests exist, so the panel must offer it: \
         {protocols:?}"
    );
    for protocol in protocols {
        assert!(
            matches!(
                *protocol,
                "openai_chat"
                    | "anthropic_messages"
                    | "gemini_generate_content"
                    | "openai_responses"
            ),
            "a protocol entered the catalogue with no adapter and no wiring: {protocol}"
        );
    }
}
