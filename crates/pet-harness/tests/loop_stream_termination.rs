//! Loop-level E2: a stream that dies mid-tool-call leaves **no** side effect.
//!
//! `crates/pet-providers/tests/stream_termination.rs` pins the provider's own
//! contract (no `[DONE]` ⇒ `Transport`, zero `on_tool_call`). This file pins the
//! *loop* half of the same story against a real socket and a real workspace: a
//! turn whose model stream ends without the terminator must end `failed` /
//! `provider_error`, must not dispatch a single tool, and must leave the
//! workspace byte-for-byte as it was — while the control run with `[DONE]`
//! writes the file, proving the fixture really can produce the side effect.
//!
//! Upstream reference (semantics only, no code copied): dsh
//! `packages/session/session-checkpoint-policy/tests/crash-recovery.e2e.ts:78-113`
//! — a tool intent is durable *before* its side effect and a missing result is
//! repaired as `ToolOutcomeUnknownError` ("Do not retry blindly"), never re-run.
//! Our loop reaches the same place by a stronger path: the truncated call never
//! becomes an operation at all (`pet-loop/src/lib.rs:1079-1091` finishes on
//! `ModelCall::Failed` before `record_model_message` or any tool branch).

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

use pet_kernel::event::{Category, TerminalState};
use pet_kernel::ports::{ModelLimits, PermissionMode, Provider};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::openai::{OpenAiCompatConfig, OpenAiCompatProvider};
use pet_store::{Store, StoreOptions};

// ---------------------------------------------------------------------------
// A real loopback endpoint, serving one SSE body per request in order.
// ---------------------------------------------------------------------------

struct Fixture {
    base_url: String,
    requests: Arc<AtomicUsize>,
}

impl Fixture {
    async fn start(bodies: Vec<String>) -> Fixture {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("local address");
        let requests = Arc::new(AtomicUsize::new(0));
        let counter = Arc::clone(&requests);
        let queue = Arc::new(Mutex::new(bodies));
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                let index = counter.fetch_add(1, Ordering::SeqCst);
                let held = {
                    let queue = queue.lock().expect("body queue");
                    let at = index.min(queue.len().saturating_sub(1));
                    queue[at].clone()
                };
                tokio::spawn(serve(stream, held));
            }
        });
        Fixture {
            base_url: format!("http://{address}"),
            requests,
        }
    }

    fn requests(&self) -> usize {
        self.requests.load(Ordering::SeqCst)
    }

    fn provider(&self) -> Arc<OpenAiCompatProvider> {
        let limits = ModelLimits::declared(131_072, 8_192).expect("declared limits");
        let config = OpenAiCompatConfig::new(&self.base_url, "loopback-model", limits);
        Arc::new(
            OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider"),
        )
    }
}

async fn serve(mut stream: TcpStream, body: String) {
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
    let response = format!(
        "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
        body.len()
    );
    let _ = stream.write_all(response.as_bytes()).await;
    let _ = stream.flush().await;
    let _ = stream.shutdown().await;
}

fn find(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    haystack
        .windows(needle.len())
        .position(|window| window == needle)
}

fn sse(value: &Value) -> String {
    let mut line = String::from("data: ");
    line.push_str(&value.to_string());
    line.push_str("\n\n");
    line
}

/// A tool call whose arguments are cut off by the end of the body: the shape a
/// dropped connection leaves behind. The wire spells the declared `fs.write` as
/// `fs_write`, and there is no `finish_reason` and no `[DONE]`.
fn truncated_tool_call_body() -> String {
    let partial = "{\"path\":\"".to_string();
    sse(&json!({
        "id": "chatcmpl-1",
        "object": "chat.completion.chunk",
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "tool_calls": [{
                "index": 0,
                "id": "call_1",
                "type": "function",
                "function": {"name": "fs_write", "arguments": partial},
            }]},
        }],
    }))
}

/// The same call, complete, with `finish_reason` in its own chunk and the
/// terminator: the control run.
fn complete_tool_call_body(path: &str, content: &str) -> String {
    let arguments = json!({"path": path, "content": content}).to_string();
    let call = json!({
        "id": "chatcmpl-2",
        "object": "chat.completion.chunk",
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "tool_calls": [{
                "index": 0,
                "id": "call_2",
                "type": "function",
                "function": {"name": "fs_write", "arguments": arguments},
            }]},
        }],
    });
    let finish = json!({
        "id": "chatcmpl-2",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    });
    let mut body = sse(&call);
    body.push_str(&sse(&finish));
    body.push_str("data: [DONE]\n\n");
    body
}

fn final_text_body(text: &str) -> String {
    let chunk = json!({
        "id": "chatcmpl-3",
        "object": "chat.completion.chunk",
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
    });
    let mut body = sse(&chunk);
    body.push_str("data: [DONE]\n\n");
    body
}

// ---------------------------------------------------------------------------
// Turn fixture: real store, real tools, real workspace, the loopback provider.
// ---------------------------------------------------------------------------

struct Turn {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    identity: Identity,
    submission: String,
    payload: Value,
}

fn turn(label: &str) -> Turn {
    let root = std::env::temp_dir().join(format!(
        "pet-loop-stream-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:loop-stream",
        1,
    ))
    .expect("store opens");
    let payload = json!({"text": "write scoped.txt", "verification": null});
    Turn {
        root,
        workspace,
        store,
        identity: Identity::new(
            "profile:test",
            "instance:loop-stream",
            1,
            "backend:local-harness",
            "session:s1",
            "branch:b1",
        )
        .with_turn("turn:stream-1"),
        submission: "submission:stream-1".to_string(),
        payload,
    }
}

impl Turn {
    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }

    fn request(&self) -> TurnRequest {
        let dedup = DedupKey::from_identity(&self.identity, &self.submission);
        let outcome = self
            .store
            .accept_submission(&dedup, &self.payload, "receipt:r1", None)
            .expect("accept");
        let receipt = outcome.receipt().clone();
        assert!(
            matches!(outcome, AcceptOutcome::New(_)),
            "the first submission of a turn must be newly accepted"
        );
        TurnRequest {
            identity: self.identity.clone(),
            submission_id: self.submission.clone(),
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&self.payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: "write scoped.txt".to_string(),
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
        let display = pet_kernel::paths::display_path(&self.workspace);
        let policy = PolicyConfig::for_workspace(&display, 1)
            .journal_root(&pet_kernel::paths::display_path(&self.root.join("store")));
        let config = LoopConfig {
            provider_id: provider.provider_id().to_string(),
            model_id: "loopback-model".to_string(),
            interactive: true,
            ui_available: true,
            mode: PermissionMode::Interactive,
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

    fn events(&self) -> Vec<pet_kernel::event::EventEnvelope> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
    }
}

fn display_path(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

// ---------------------------------------------------------------------------
// The two runs
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_stream_that_dies_mid_tool_call_never_executes_the_tool() {
    let probe = turn("truncated");
    let fixture = Fixture::start(vec![truncated_tool_call_body()]).await;
    let runner = probe.runner(fixture.provider());

    let report = runner
        .run_turn(probe.request(), probe.control())
        .await
        .expect("turn runs");

    assert!(
        fixture.requests() >= 1,
        "the loopback endpoint must have been used"
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::Failed,
        "a stream without [DONE] is not a finished answer"
    );
    let codes: Vec<String> = report
        .reason_codes
        .iter()
        .map(|reason| reason.code.clone())
        .collect();
    assert!(
        codes.iter().any(|code| code == "provider_error"),
        "the terminal must name the provider failure, got {codes:?}"
    );
    assert_eq!(report.tool_executions, 0, "{report:?}");

    // Zero side effects: no file, no tool call, no operation ever started.
    let leftovers: Vec<String> = std::fs::read_dir(&probe.workspace)
        .expect("workspace lists")
        .filter_map(|entry| entry.ok())
        .map(|entry| entry.file_name().to_string_lossy().into_owned())
        .collect();
    assert!(
        leftovers.is_empty(),
        "the truncated tool call must not touch the workspace, found {leftovers:?}"
    );
    let events = probe.events();
    assert!(
        !events
            .iter()
            .any(|event| event.category == Category::ToolCall),
        "no tool_call may be recorded for a call that was never completed"
    );
    assert!(!events
        .iter()
        .any(|event| event.category == Category::ToolResult));
    assert!(
        !events
            .iter()
            .any(|event| event.category == Category::OperationTransition),
        "no operation may start from a truncated call"
    );
    probe.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_same_call_with_a_terminator_does_write_the_file() {
    // Control run for the case above: this fixture really can produce the side
    // effect, so the empty workspace there is the terminator's doing and not a
    // tool that never worked.
    let probe = turn("complete");
    let target = probe.workspace.join("scoped.txt");
    let wire_target = display_path(&target);
    let fixture = Fixture::start(vec![
        complete_tool_call_body(&wire_target, "written by the loop"),
        final_text_body("done"),
    ])
    .await;
    let runner = probe.runner(fixture.provider());

    let report = runner
        .run_turn(probe.request(), probe.control())
        .await
        .expect("turn runs");

    // The control run's point is the side effect, not the terminal state: without a
    // verification spec the product refuses to claim completion
    // (`verification_inconclusive` since D4.5-A8 — nothing judged the turn), which is
    // the honest answer and is asserted in `verification_inconclusive.rs`.
    assert_eq!(
        std::fs::read_to_string(&target).expect("the control run writes the file"),
        "written by the loop"
    );
    assert_eq!(report.tool_executions, 1, "{report:?}");
    let events = probe.events();
    let result = events
        .into_iter()
        .find(|event| event.category == Category::ToolResult)
        .expect("the control run settles the tool");
    assert_eq!(result.payload["outcome"], "succeeded", "{result:?}");
    assert_eq!(report.answer, "done", "{report:?}");
    probe.cleanup();
}
