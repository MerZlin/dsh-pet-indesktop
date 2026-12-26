//! Preamble + pruned tool call under `Length` must keep working through event record and
//! replay: both the live turn recorded through `ProviderRecorder` and a later turn served
//! by `ReplayProvider` from the fixture file reissue the complete write with tools attached
//! and execute it, rather than entering the no-tool `finalize_length` path.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

use pet_kernel::event::{Category, TerminalState};
use pet_kernel::ports::{
    CapabilityState, ModelCapabilities, ModelLimits, PermissionMode, Provider,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnReport, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::openai::{OpenAiCompatConfig, OpenAiCompatProvider, ReasoningDialect};
use pet_providers::provider_record::ProviderRecorder;
use pet_providers::provider_replay::{ReplayFixture, ReplayProvider};
use pet_store::{Store, StoreOptions};

const OUTPUT_BUDGET: u64 = 8_192;
const FINAL_ANSWER: &str = "完成：已写入 scoped.txt。";
const WRITTEN_BODY: &str = "written after work continuation";

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn fixture_temp_path(label: &str) -> PathBuf {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    std::env::temp_dir().join(format!(
        "pet-pruned-record-replay-{label}-{}-{}.json",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ))
}

fn sse(value: &Value) -> String {
    format!("data: {value}\n\n")
}

fn preamble_pruned_write_body() -> String {
    let mut body = sse(&json!({
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Now I will write scoped.txt:"}}]
    }));
    body.push_str(&sse(&json!({
        "choices": [{"index": 0, "delta": {"tool_calls": [{
            "index": 0,
            "id": "call_cut_write",
            "type": "function",
            "function": {"name": "fs_write", "arguments": "{\"path\":\"scoped.txt\","}
        }]}}]
    })));
    body.push_str(&sse(&json!({
        "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}]
    })));
    body.push_str(&sse(&json!({
        "choices": [],
        "usage": {
            "prompt_tokens": 100,
            "completion_tokens": OUTPUT_BUDGET,
            "total_tokens": 100 + OUTPUT_BUDGET,
            "completion_tokens_details": {"reasoning_tokens": 100}
        }
    })));
    body.push_str("data: [DONE]\n\n");
    body
}

fn complete_write_body() -> String {
    let arguments = json!({"path": "scoped.txt", "content": WRITTEN_BODY}).to_string();
    let mut body = sse(&json!({
        "choices": [{"index": 0, "delta": {"role": "assistant", "tool_calls": [{
            "index": 0,
            "id": "call_2",
            "type": "function",
            "function": {"name": "fs_write", "arguments": arguments}
        }]}}]
    }));
    body.push_str(&sse(&json!({
        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]
    })));
    body.push_str(&sse(&json!({
        "choices": [],
        "usage": {"prompt_tokens": 100, "completion_tokens": 40, "total_tokens": 140}
    })));
    body.push_str("data: [DONE]\n\n");
    body
}

fn stop_text_body(text: &str) -> String {
    let mut body = sse(&json!({
        "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": "stop"}]
    }));
    body.push_str(&sse(&json!({
        "choices": [],
        "usage": {"prompt_tokens": 100, "completion_tokens": 30, "total_tokens": 130}
    })));
    body.push_str("data: [DONE]\n\n");
    body
}

fn reply_for(body: &str, tools_requests: &AtomicUsize) -> String {
    let start = body.find('{').unwrap_or(0);
    let request: Value = serde_json::from_str(&body[start..]).unwrap_or(Value::Null);
    let has_tools = request
        .get("tools")
        .and_then(Value::as_array)
        .is_some_and(|tools| !tools.is_empty());
    if !has_tools {
        return stop_text_body("prose continuation pretending the work is done");
    }
    match tools_requests.fetch_add(1, Ordering::SeqCst) {
        0 => preamble_pruned_write_body(),
        1 => complete_write_body(),
        _ => stop_text_body(FINAL_ANSWER),
    }
}

async fn read_request(mut stream: TcpStream) -> Option<(TcpStream, String)> {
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
    Some((stream, String::from_utf8_lossy(&buffer).to_string()))
}

struct Endpoint {
    base_url: String,
    bodies: Arc<Mutex<Vec<String>>>,
}

impl Endpoint {
    async fn start() -> Endpoint {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("local address");
        let bodies = Arc::new(Mutex::new(Vec::new()));
        let tools_requests = Arc::new(AtomicUsize::new(0));
        let captured = Arc::clone(&bodies);
        let counter = Arc::clone(&tools_requests);
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                let captured = Arc::clone(&captured);
                let counter = Arc::clone(&counter);
                tokio::spawn(async move {
                    let Some((mut stream, body)) = read_request(stream).await else {
                        return;
                    };
                    let reply = reply_for(&body, &counter);
                    captured.lock().expect("bodies").push(body);
                    let response = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{reply}",
                        reply.len()
                    );
                    let _ = stream.write_all(response.as_bytes()).await;
                    let _ = stream.flush().await;
                    let _ = stream.shutdown().await;
                });
            }
        });
        Endpoint {
            base_url: format!("http://{address}"),
            bodies,
        }
    }

    fn requests(&self) -> usize {
        self.bodies.lock().expect("bodies").len()
    }

    fn tool_carrying_requests(&self) -> usize {
        self.bodies
            .lock()
            .expect("bodies")
            .iter()
            .filter(|body| {
                let start = body.find('{').unwrap_or(0);
                let value: Value = serde_json::from_str(&body[start..]).expect("json body");
                value["tools"]
                    .as_array()
                    .is_some_and(|tools| !tools.is_empty())
            })
            .count()
    }

    fn provider(&self) -> OpenAiCompatProvider {
        let limits = ModelLimits {
            context_window: 1_048_576,
            max_output_tokens: 393_216,
        };
        let mut config = OpenAiCompatConfig::new(&self.base_url, "deepseek-flash", limits);
        config.reasoning_dialect = ReasoningDialect::ThinkingType;
        config.capabilities = ModelCapabilities::declared(
            limits,
            CapabilityState::Unknown,
            CapabilityState::Unknown,
            CapabilityState::Unknown,
        );
        OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider")
    }
}

struct Turn {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    identity: Identity,
}

impl Turn {
    fn new(label: &str) -> Turn {
        let root = std::env::temp_dir().join(format!(
            "pet-pruned-record-replay-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:pruned-record-replay",
            1,
        ))
        .expect("store opens");
        Turn {
            root,
            workspace,
            store,
            identity: Identity::new(
                "profile:test",
                "instance:pruned-record-replay",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:pruned-record-replay"),
        }
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }

    fn request(&self) -> TurnRequest {
        let payload = json!({"text": "write scoped.txt and report", "verification": null});
        let submission_id = "submission:pruned-record-replay";
        let dedup = DedupKey::from_identity(&self.identity, submission_id);
        let outcome = self
            .store
            .accept_submission(&dedup, &payload, "receipt:pruned-record-replay", None)
            .expect("accept");
        let receipt = outcome.receipt().clone();
        assert!(matches!(outcome, AcceptOutcome::New(_)));
        TurnRequest {
            identity: self.identity.clone(),
            submission_id: submission_id.to_string(),
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: "write scoped.txt and report".to_string(),
            verification: None,
            attachments: Vec::new(),
        }
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(pet_loop::NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    fn runner(&self, provider: Arc<dyn Provider>) -> TurnRunner {
        let policy = PolicyConfig::for_workspace(&display(&self.workspace), 1)
            .journal_root(&display(&self.root.join("store")));
        let config = LoopConfig {
            provider_id: provider.provider_id().to_string(),
            model_id: "deepseek-flash".to_string(),
            interactive: true,
            ui_available: true,
            mode: PermissionMode::Interactive,
            max_output_tokens: Some(OUTPUT_BUDGET),
            environment_tail: false,
            ..LoopConfig::default()
        };
        TurnRunner::new(
            self.store.clone(),
            provider,
            pet_tools::registry(&self.workspace),
            policy,
            Arc::new(ProcessVerifier::new()),
            config,
        )
    }
}

async fn run_turn(turn: &Turn, provider: Arc<dyn Provider>) -> TurnReport {
    turn.runner(provider)
        .run_turn(turn.request(), turn.control())
        .await
        .expect("turn settles with a report")
}

fn assert_work_continuation_outcome(label: &str, turn: &Turn, report: &TurnReport) {
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{label}: expected honest unverified delivery after real write, got {:?} reasons {:?}",
        report.terminal_state,
        report.reason_codes
    );
    assert_eq!(report.answer, FINAL_ANSWER, "{label}: final answer text");
    assert_eq!(
        report.finalization_attempts, 0,
        "{label}: pruned work must spend tools-attached work continuations, not finalize_length"
    );
    assert!(
        report.finalization_records.is_empty(),
        "{label}: no finalization record may exist for a work continuation"
    );
    assert_eq!(
        report.model_calls, 3,
        "{label}: expected cut round, reissued write round, final answer"
    );
    assert_eq!(
        std::fs::read_to_string(turn.workspace.join("scoped.txt")).unwrap_or_else(|error| panic!(
            "{label}: scoped.txt must exist and be readable: {error}"
        )),
        WRITTEN_BODY,
        "{label}: the reissued complete write must really execute"
    );
    assert_eq!(
        turn.store
            .read_all_events("session:s1", "branch:b1")
            .expect("events")
            .iter()
            .filter(|event| event.category == Category::ToolCall)
            .count(),
        1,
        "{label}: only the reissued complete tool call became a durable tool_call"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn live_recorded_preamble_pruned_length_uses_work_continuation_and_writes_file() {
    let endpoint = Endpoint::start().await;
    let turn = Turn::new("live-record");
    let fixture_path = fixture_temp_path("live-record");
    let _ = std::fs::remove_file(&fixture_path);
    let recorder = Arc::new(
        ProviderRecorder::new(
            endpoint.provider(),
            &fixture_path,
            "live-record",
            "openai_chat",
        )
        .with_workspace_root(display(&turn.workspace)),
    );
    let provider: Arc<dyn Provider> = recorder.clone();
    let report = run_turn(&turn, provider).await;

    assert_work_continuation_outcome("live-recorded", &turn, &report);
    assert_eq!(endpoint.requests(), 3);
    assert_eq!(endpoint.tool_carrying_requests(), 3);

    let written = recorder.finish().expect("recorder finishes fixture");
    assert_eq!(written.format_version, 3);
    let first_responses =
        serde_json::to_value(&written.requests[0].attempts[0].responses).expect("serialize");
    let complete = first_responses
        .as_array()
        .and_then(|items| items.iter().find(|item| item["kind"] == "complete"))
        .expect("first attempt has a complete response");
    assert_eq!(
        complete.get("pruned_tool_calls").and_then(Value::as_u64),
        Some(1),
        "recorded complete event must carry optional pruned_tool_calls=1: {complete}"
    );

    turn.cleanup();
    let _ = std::fs::remove_file(&fixture_path);
}

#[tokio::test(flavor = "multi_thread")]
async fn replayed_pruned_preamble_length_uses_work_continuation_and_writes_file() {
    let endpoint = Endpoint::start().await;
    let record_turn = Turn::new("record-source");
    let fixture_path = fixture_temp_path("replay-source");
    let _ = std::fs::remove_file(&fixture_path);
    let recorder = Arc::new(
        ProviderRecorder::new(
            endpoint.provider(),
            &fixture_path,
            "replay-source",
            "openai_chat",
        )
        .with_workspace_root(display(&record_turn.workspace)),
    );
    let provider: Arc<dyn Provider> = recorder.clone();
    let _ = run_turn(&record_turn, provider).await;
    recorder.finish().expect("recorder writes fixture file");

    let loaded = ReplayFixture::load(&fixture_path).expect("fixture file reads back");
    let replay_turn = Turn::new("replay-target");
    let replay =
        Arc::new(ReplayProvider::new(loaded).with_workspace_root(display(&replay_turn.workspace)));
    let provider: Arc<dyn Provider> = replay;
    let report = run_turn(&replay_turn, provider).await;

    assert_work_continuation_outcome("replayed", &replay_turn, &report);
    assert_eq!(
        endpoint.requests(),
        3,
        "replay must answer entirely from the fixture and never touch the endpoint again"
    );

    record_turn.cleanup();
    replay_turn.cleanup();
    let _ = std::fs::remove_file(&fixture_path);
}
