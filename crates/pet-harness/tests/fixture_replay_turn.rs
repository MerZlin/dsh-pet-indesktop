//! A whole `run` turn, replayed from a recorded fixture with nothing to dial.
//!
//! The unit in `pet-providers/tests/provider_record.rs` proves one exchange. This
//! file proves the thing Batch 0 is actually about: a recorded turn — tool call, tool
//! result, answer, terminal state — replays through the same loop and reports the same
//! numbers, twice, with the endpoint that produced it gone.
//!
//! How the fixture is produced: the first run is a **real** turn against a loopback
//! endpoint, so the request bodies in the fixture are the bytes the adapter put on a
//! socket and the answers are the bytes that came back. Then that endpoint is shut down
//! and the fixture is the only copy of it. Everything after that runs with no network.
//!
//! Why the same workspace path for every run: the system prompt names it, so two
//! different paths would be two different prompts — and a fixture that only matches its
//! own machine is not a fixture.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

use pet_harness::{run_one_shot, ApprovalPolicy, HarnessConfig};
use pet_kernel::event::TerminalState;
use pet_providers::provider_record::{RecordedRequestIn, RecordedResponseIn, WireRecorder};
use pet_providers::provider_replay::{
    NormalizationKind, ReplayFixture, ReplayProvider, ResponseFraming,
};
use pet_providers::{OpenAiCompatConfig, OpenAiCompatProvider};

/// One SSE stream from a list of JSON events, terminated the way an endpoint ends one.
fn sse(events: Vec<Value>) -> String {
    let mut out = String::new();
    for event in events {
        out.push_str("data: ");
        out.push_str(&serde_json::to_string(&event).expect("event serializes"));
        out.push_str("\n\n");
    }
    out.push_str("data: [DONE]\n\n");
    out
}

/// The tool call the model makes on its first request.
///
/// The argument string arrives in two deltas, which is how a real endpoint streams it: the
/// adapter has to join them before the call can be dispatched.
fn tool_call_stream(path: &str) -> String {
    let arguments = json!({"path": path, "content": "fixture body"}).to_string();
    let cut = arguments
        .char_indices()
        .nth(arguments.chars().count() / 2)
        .map(|(index, _)| index)
        .unwrap_or(0);
    let (head, tail) = arguments.split_at(cut);
    sse(vec![
        json!({
            "id": "chatcmpl-call",
            "choices": [{"index": 0, "delta": {
                "role": "assistant",
                "tool_calls": [{
                    "index": 0, "id": "call_1", "type": "function",
                    "function": {"name": "fs_write", "arguments": head}
                }]
            }}]
        }),
        json!({
            "id": "chatcmpl-call",
            "choices": [{"index": 0, "delta": {
                "tool_calls": [{"index": 0, "function": {"arguments": tail}}]
            }}]
        }),
        json!({
            "id": "chatcmpl-call",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}]
        }),
        json!({
            "id": "chatcmpl-call",
            "choices": [],
            "usage": {"prompt_tokens": 210, "completion_tokens": 31, "total_tokens": 241}
        }),
    ])
}

/// The answer the model gives once the tool result is in.
fn answer_stream() -> String {
    sse(vec![
        json!({
            "id": "chatcmpl-answer",
            "choices": [{"index": 0, "delta": {
                "role": "assistant",
                "content": "报告写好了，在 workspace/report.txt。"
            }}]
        }),
        json!({
            "id": "chatcmpl-answer",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]
        }),
        json!({
            "id": "chatcmpl-answer",
            "choices": [],
            "usage": {"prompt_tokens": 268, "completion_tokens": 24, "total_tokens": 292}
        }),
    ])
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-fixture-turn-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

struct Stub {
    base_url: String,
    bodies: Arc<Mutex<Vec<Vec<u8>>>>,
    served: Arc<AtomicUsize>,
    stop: Arc<AtomicBool>,
    connections: Arc<AtomicUsize>,
}

impl Stub {
    async fn start(answers: Vec<String>) -> Stub {
        let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
        let address = listener.local_addr().expect("address");
        let bodies = Arc::new(Mutex::new(Vec::new()));
        let served = Arc::new(AtomicUsize::new(0));
        let stop = Arc::new(AtomicBool::new(false));
        let connections = Arc::new(AtomicUsize::new(0));
        let sink = Arc::clone(&bodies);
        let count = Arc::clone(&served);
        let halted = Arc::clone(&stop);
        let opened = Arc::clone(&connections);
        let answers = Arc::new(answers);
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
                opened.fetch_add(1, Ordering::SeqCst);
                let index = count.fetch_add(1, Ordering::SeqCst);
                let answer = answers
                    .get(index)
                    .or_else(|| answers.last())
                    .cloned()
                    .unwrap_or_default();
                let sink = Arc::clone(&sink);
                tokio::spawn(async move {
                    serve(stream, &answer, sink).await;
                });
            }
        });
        Stub {
            base_url: format!("http://{address}/v1"),
            bodies,
            served,
            stop,
            connections,
        }
    }

    fn provider(&self) -> OpenAiCompatProvider {
        let config = OpenAiCompatConfig::new(&self.base_url, "fixture-model", limits());
        OpenAiCompatProvider::with_key(config, "sk-fixture-turn-not-a-real-key").expect("provider")
    }

    fn shutdown(&self) {
        self.stop.store(true, Ordering::SeqCst);
    }

    fn connections(&self) -> usize {
        self.connections.load(Ordering::SeqCst)
    }

    fn served(&self) -> usize {
        self.served.load(Ordering::SeqCst)
    }

    fn bodies(&self) -> Vec<Vec<u8>> {
        self.bodies.lock().expect("bodies").clone()
    }
}

async fn serve(mut stream: TcpStream, answer: &str, sink: Arc<Mutex<Vec<Vec<u8>>>>) {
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
        if buffer.len() > 256 * 1_024 {
            return;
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
    sink.lock()
        .expect("bodies")
        .push(buffer[head_end..].to_vec());
    let reply = format!(
        "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\n\
         Connection: close\r\n\r\n{answer}",
        answer.len()
    );
    let _ = stream.write_all(reply.as_bytes()).await;
    let _ = stream.flush().await;
    let _ = stream.shutdown().await;
}

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack
        .windows(needle.len())
        .position(|window| window == needle)
}

fn limits() -> pet_kernel::ports::ModelLimits {
    pet_kernel::ports::ModelLimits::declared(131_072, 8_192).expect("limits")
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn submission(session: &str) -> Value {
    json!({
        "text": "把这份实验报告补完，写到 workspace/report.txt",
        "sessionId": session,
        "branchId": "branch:main"
    })
}

/// One run's audit: the numbers two replays have to agree on.
#[derive(Debug, PartialEq)]
struct Audit {
    terminal: TerminalState,
    codes: Vec<String>,
    answer: String,
    model_calls: u64,
    tool_executions: u64,
    tokens_measured: u64,
    usage_complete: bool,
    request_count: usize,
}

fn audit(report: &pet_loop::TurnReport) -> Audit {
    Audit {
        terminal: report.terminal_state,
        codes: report
            .reason_codes
            .iter()
            .map(|code| code.code.clone())
            .collect(),
        answer: report.answer.clone(),
        model_calls: report.model_calls,
        tool_executions: report.tool_executions,
        tokens_measured: report.tokens_measured,
        usage_complete: report.usage_complete,
        request_count: report.request_usage.len(),
    }
}

fn fresh_store(root: &Path, label: &str) -> PathBuf {
    let store = root.join("store").join(label);
    let _ = std::fs::remove_dir_all(&store);
    store
}

fn clear_workspace(root: &Path) {
    let workspace = root.join("workspace");
    let _ = std::fs::remove_dir_all(&workspace);
    std::fs::create_dir_all(&workspace).expect("workspace");
}

#[tokio::test(flavor = "multi_thread")]
async fn a_recorded_run_replays_twice_with_the_same_numbers_and_no_socket() {
    let root = temp_root("turn");
    let workspace = root.join("workspace");
    let report_path = workspace.join("report.txt");
    let fixture_path = root.join("fixture.json");
    let secret = "sk-fixture-turn-not-a-real-key";

    // ---- 1. Record: a real turn, answered by a loopback endpoint. -------------------
    let stub = Stub::start(vec![
        tool_call_stream(&display(&report_path)),
        answer_stream(),
    ])
    .await;
    let live = run_one_shot(
        HarnessConfig::new(fresh_store(&root, "live"), &workspace),
        submission("session:fixture-live"),
        Arc::new(stub.provider()),
        ApprovalPolicy::Allow,
    )
    .await
    .expect("the live turn runs");
    assert_eq!(stub.served(), 2, "one tool round is two requests");

    let bodies = stub.bodies();
    assert_eq!(bodies.len(), 2);
    let mut recorder = WireRecorder::new(
        "run-turn-fixture",
        "openai_chat",
        "openai-compatible:fixture-model",
        "fixture-model",
        Some(limits()),
    );
    // The only two positions allowed to differ between the recording and a replay: the
    // operation id the loop mints for the tool call, and the id the answering tool message
    // quotes back. The live context block is message 2 and the environment line is message
    // 3, so the assistant tool call is 4 and the tool result is 5. Everything else — the
    // system prompt, the tools, the argument JSON, the tool result — is compared byte for byte.
    const TOOL_CALL_ID: &str = "/messages/4/tool_calls/0/id";
    const TOOL_RESULT_ID: &str = "/messages/5/tool_call_id";
    recorder.declare_normalization(
        TOOL_CALL_ID,
        NormalizationKind::Id,
        "the loop mints a fresh operation id for every dispatched tool call",
    );
    recorder.declare_normalization(
        TOOL_RESULT_ID,
        NormalizationKind::Id,
        "the tool message quotes that same freshly minted operation id",
    );
    let answers = [tool_call_stream(&display(&report_path)), answer_stream()];
    for (index, body) in bodies.iter().enumerate() {
        let parsed: Value = serde_json::from_slice(body).expect("the wire body is JSON");
        recorder.record(
            RecordedRequestIn {
                method: "POST".to_string(),
                path: "/v1/chat/completions".to_string(),
                header_names: vec!["authorization".to_string(), "content-type".to_string()],
                body: parsed,
            },
            RecordedResponseIn {
                status: 200,
                header_names: vec!["content-type".to_string(), "content-length".to_string()],
                body: answers[index].clone(),
                framing: ResponseFraming::Sse,
                // The measurement the live turn itself recorded for this request.
                usage: Some(live.request_usage[index].usage.clone()),
                failure: None,
                attempts: Some(1),
            },
        );
    }
    recorder
        .finish(&fixture_path, &[secret])
        .expect("the fixture is written");
    stub.shutdown();

    // ---- 2. Replay twice, with the endpoint gone. ----------------------------------
    let codec = || {
        let mut config =
            OpenAiCompatConfig::new("http://fixture.invalid/v1", "fixture-model", limits());
        // The replay holds this object only for its encoder and decoder. `None` is the
        // statement that it has no credential: a codec that carried one would be a
        // credential inside a test double.
        config.auth_mode = pet_providers::AuthMode::None;
        Arc::new(OpenAiCompatProvider::without_key(config).expect("a codec with no credential"))
    };

    let sockets_before = stub.connections();
    let first_provider = Arc::new(
        ReplayProvider::wired(
            ReplayFixture::load(&fixture_path).expect("the fixture reads back"),
            codec(),
        )
        .expect("an openai_chat fixture replayed by its own codec"),
    );
    clear_workspace(&root);
    let first = run_one_shot(
        HarnessConfig::new(fresh_store(&root, "replay-1"), &workspace),
        submission("session:fixture-replay-1"),
        first_provider.clone(),
        ApprovalPolicy::Allow,
    )
    .await
    .expect("the recorded turn replays");
    assert_eq!(
        stub.connections(),
        sockets_before,
        "the replay opened no socket"
    );
    assert_eq!(first_provider.call_count(), 2, "two exchanges were needed");
    let decisions = first_provider.decisions();
    assert_eq!(
        decisions.len(),
        2,
        "both requests were served by the fixture"
    );
    assert!(
        decisions[0].byte_identical,
        "the first request (no tool call yet) replayed byte for byte: recorded {}, ours {}",
        decisions[0].recorded_digest, decisions[0].request_digest
    );
    assert!(
        decisions[0].normalized_pointers_differing.is_empty(),
        "and nothing had to be normalized: {:?}",
        decisions[0].normalized_pointers_differing
    );
    assert_eq!(
        decisions[1].normalized_pointers_differing,
        vec![TOOL_CALL_ID.to_string(), TOOL_RESULT_ID.to_string()],
        "the second request differs at the two declared id positions and nowhere else"
    );
    assert!(
        !decisions[1].byte_identical,
        "the declared positions really did move, so the raw bodies are not equal"
    );
    for decision in &decisions {
        assert_eq!(decision.status, 200);
    }

    let second_provider = Arc::new(
        ReplayProvider::wired(
            ReplayFixture::load(&fixture_path).expect("the fixture reads back"),
            codec(),
        )
        .expect("the same fixture, replayed again"),
    );
    clear_workspace(&root);
    let second = run_one_shot(
        HarnessConfig::new(fresh_store(&root, "replay-2"), &workspace),
        submission("session:fixture-replay-2"),
        second_provider.clone(),
        ApprovalPolicy::Allow,
    )
    .await
    .expect("the same fixture replays again");
    assert_eq!(second_provider.call_count(), 2);
    assert_eq!(stub.connections(), sockets_before, "still no socket");

    // ---- 3. The two replays agree, and they agree with the live turn. --------------
    let first_audit = audit(&first);
    let second_audit = audit(&second);
    assert_eq!(
        first_audit, second_audit,
        "the same fixture twice is the same turn"
    );
    assert_eq!(
        first_audit.terminal,
        TerminalState::DeliveredUnverified,
        "live={:?} first={:?} codes={:?}",
        audit(&live),
        first_audit,
        first.reason_codes
    );
    assert_eq!(
        first_audit.codes,
        vec!["delivered_without_criteria".to_string()]
    );
    assert_eq!(first_audit.model_calls, 2);
    assert_eq!(first_audit.tool_executions, 1);
    let measured: u64 = live
        .request_usage
        .iter()
        .map(|record| record.usage.total())
        .sum();
    assert_eq!(
        first_audit.tokens_measured, measured,
        "the replayed turn measures exactly what the recorded turn measured"
    );
    assert_eq!(measured, 533, "241 + 292, the two recorded reports");
    assert!(first_audit.usage_complete);
    assert_eq!(
        audit(&live),
        first_audit,
        "the replay is the live turn, not an approximation of it"
    );

    // The answer really was assembled from the recorded bytes, and the tool really ran.
    assert!(
        first.answer.contains("report.txt"),
        "the replayed answer names the file: {:?}",
        first.answer
    );
    let written = std::fs::read_to_string(&report_path).expect("the replayed tool wrote the file");
    assert_eq!(written, "fixture body");

    eprintln!(
        "fixture turn: live={:?} replay-1={:?} replay-2={:?} sockets={} decisions={:?}",
        audit(&live),
        first_audit,
        second_audit,
        stub.connections(),
        decisions
            .iter()
            .map(|decision| (
                decision.sequence,
                decision.byte_identical,
                decision.normalized_pointers_differing.clone()
            ))
            .collect::<Vec<_>>()
    );
    let _ = std::fs::remove_dir_all(&root);
}
