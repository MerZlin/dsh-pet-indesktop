//! A kill that lands **after** the tool's side effect and **before** its receipt.
//!
//! `l2_kill_during_execute.rs` covers the near side of the execute barrier: it kills the child
//! at [`failpoint::EXECUTE_AFTER_STARTED`] and asserts that the file the tool would have
//! written is **not** there. That test therefore never exercises the window this file exists
//! for — a real effect already committed to the workspace whose `tool_result` row never landed.
//!
//! The two windows need separate cases because they are not the same failure mode:
//!
//! * on the near side, "no result means nothing happened" is *true*, so a recovery that
//!   assumes it passes the test while being wrong in general;
//! * here the same assumption is false and observable: bytes are on disk. A recovery that
//!   resolved `started` by assuming the tool never ran would let a branch continue over a file
//!   that already changed, and a retry would apply the effect twice.
//!
//! What recovery can read is deliberately identical in both windows — `started` is durable, no
//! `tool_result` exists — which is the whole argument for `manual_required`: nothing in the
//! store separates "may have happened" from "did happen", so the machine must not decide.
//!
//! The assertions are in three layers, and each names the promise it holds:
//!
//! 1. **Nothing was invented.** The side effect really happened — the file is on disk with the
//!    exact bytes the call asked for, and no staging file was left behind.
//! 2. **Nothing was lost.** In the dead instance's epoch the `started` transition and the
//!    operation row that projects it are both on disk, and there are zero `tool_result` rows.
//! 3. **Nothing was replayed.** `recover` runs no model and re-runs no tool; the operation goes
//!    `started → unknown` with `reconcile.method = manual_required`; the turn's terminal is
//!    `failed` with `executionQuiescent = false`; and no `reconciled` transition is written at
//!    all — that record belongs to whoever checks the outside world.
//!
//! In addition to the in-process seam test below, the file drives the real `pet-harness`
//! binary and a real loopback OpenAI-compatible endpoint: the process is killed while the
//! request after a completed `fs.write` is still waiting for its answer, then a second
//! `pet-harness` process recovers the same store, session and workspace through the
//! production `Harness::open` path. That case uses the live HTTP adapter (`--provider openai`),
//! never the CLI record/replay fixture, so the recovery evidence is separate from replay tests.

use std::io::{Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_kernel::event::{Category, OperationState, Outcome, TerminalState};
use pet_kernel::failpoint;
use pet_kernel::ports::PermissionMode;
use pet_kernel::CancelToken;
use pet_kernel::Identity;
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

const CHILD_FLAG: &str = "L2_AFTER_EFFECT_KILL_CHILD";
const CHILD_ROOT: &str = "L2_AFTER_EFFECT_KILL_ROOT";
const CHILD_MARKER: &str = "L2_AFTER_EFFECT_KILL_MARKER";
const TEST_NAME: &str = "kill_after_effect_driver";

const SESSION: &str = "session:kill-effect";
const BRANCH: &str = "branch:b1";
const TURN: &str = "turn:t1";
/// The bytes the tool is asked to write. Content is compared, not mere existence: an empty or
/// half-written file would mean the seam was reached inside `write_atomically` rather than
/// after it, and "the effect landed" would be an overstatement.
const WRITTEN: &str = "the bytes that landed before the receipt";
const PROCESS_PROFILE: &str = "profile:l2-after-effect-process";
const PROCESS_SESSION: &str = "session:l2-after-effect-process";
const PROCESS_BRANCH: &str = "branch:main";
const PROCESS_SUBMISSION: &str = "submission:l2-after-effect-process";
const FOLLOW_UP_SUBMISSION: &str = "submission:l2-after-effect-follow-up";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-l2-after-effect-kill-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("scratch dir");
    root
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn identity(epoch: u64) -> Identity {
    Identity::new(
        "profile:test",
        "instance:kill-effect",
        epoch,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn(TURN)
}

fn store(root: &Path, epoch: u64) -> Store {
    Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:kill-effect",
        epoch,
    ))
    .expect("store opens")
}

/// The child: arm the seam, run one real turn, stop once the write is on disk and its receipt
/// is not.
///
/// The tool here is the production `fs.write` from `pet_tools::registry`, i.e. the same
/// `write_atomically` every other write goes through, so the effect the parent asserts on is
/// produced by the shipping code path rather than by a fixture.
fn run_child() -> ! {
    let root = PathBuf::from(std::env::var(CHILD_ROOT).expect("child root"));
    let marker = PathBuf::from(std::env::var(CHILD_MARKER).expect("child marker"));
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");

    let seam = failpoint::arm(failpoint::EXECUTE_AFTER_EFFECT);
    let target = workspace.join("written.txt");
    let store = store(&root, 1);
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({"path": display(&target), "content": WRITTEN}),
            delay_ms: None,
        }]),
    ])));
    let config = LoopConfig {
        provider_id: provider.script().provider_id.clone(),
        model_id: provider.script().model_id.clone(),
        mode: PermissionMode::Interactive,
        interactive: true,
        ui_available: true,
        ..LoopConfig::default()
    };
    let runner = TurnRunner::new(
        store.clone(),
        provider,
        pet_tools::registry(&workspace),
        PolicyConfig::for_workspace(&display(&workspace), 1)
            .journal_root(&display(&root.join("store"))),
        Arc::new(ProcessVerifier::new()),
        config,
    );

    let identity = identity(1);
    let payload = json!({"text": "write it"});
    let dedup = pet_kernel::DedupKey::from_identity(&identity, "submission:kill-effect");
    let receipt = match store
        .accept_submission(&dedup, &payload, "receipt:kill-effect", None)
        .expect("accept")
    {
        pet_kernel::AcceptOutcome::New(receipt) | pet_kernel::AcceptOutcome::Duplicate(receipt) => {
            receipt
        }
        pet_kernel::AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
    };
    let request = TurnRequest {
        identity,
        submission_id: "submission:kill-effect".to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: "write it".to_string(),
        verification: None,
        attachments: Vec::new(),
    };
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };

    // The turn runs on its own thread so this one can report the seam and then wait to be
    // killed; the seam blocks the turn's thread, which is exactly the state under test.
    let turn = std::thread::spawn(move || {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .expect("runtime");
        let _ = runtime.block_on(runner.run_turn(request, control));
    });
    if !seam.wait_hit(Duration::from_secs(120)) {
        jump_out(&marker, b"missed");
    }
    let _ = turn;
    jump_out(&marker, failpoint::EXECUTE_AFTER_EFFECT.as_bytes());
}

fn jump_out(marker: &Path, note: &[u8]) -> ! {
    std::fs::write(marker, note).expect("write marker");
    // The parent kills this process; the loop is only here so nothing else runs.
    loop {
        std::thread::sleep(Duration::from_millis(50));
    }
}

#[test]
fn kill_after_effect_driver() {
    if std::env::var(CHILD_FLAG).is_ok() {
        run_child();
    }
}

/// The kill lands after the write is on disk and before its `tool_result`, and the restart
/// neither assumes the effect away nor repeats it.
#[test]
fn a_kill_after_the_side_effect_before_the_receipt_is_handed_to_a_person_not_replayed() {
    let root = temp_root("main");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let target = workspace.join("written.txt");
    let marker = root.join("crash-marker");

    let mut child = Command::new(std::env::current_exe().expect("test executable"))
        .arg("--exact")
        .arg(TEST_NAME)
        .arg("--test-threads=1")
        .env(CHILD_FLAG, "1")
        .env(CHILD_ROOT, &root)
        .env(CHILD_MARKER, &marker)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .expect("spawn the crash child");

    let deadline = Instant::now() + Duration::from_secs(180);
    while Instant::now() < deadline {
        if marker.is_file() {
            break;
        }
        if let Some(status) = child.try_wait().expect("poll the child") {
            let note = std::fs::read_to_string(&marker).unwrap_or_default();
            panic!("the child left before reaching the seam ({status:?}), marker: {note:?}");
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    let reached = std::fs::read_to_string(&marker).unwrap_or_default();
    assert_eq!(
        reached,
        failpoint::EXECUTE_AFTER_EFFECT,
        "the child stopped at the seam under test; it reported {reached:?}"
    );
    // Abrupt termination: the process never unwinds, never flushes, never returns. Whatever is
    // on disk now is what the process had committed, which is the input recovery will read.
    child.kill().expect("kill the stopped child");
    let status = child.wait().expect("reap the child");
    assert!(
        !status.success(),
        "the probe has to end in a kill, not a clean exit: {status:?}"
    );

    // -- (1) nothing was invented: the effect really happened ------------------------------
    // The seam is reached only after `Tool::execute` returned, so the write it performs has
    // already been published by `write_atomically` (temp file, `sync_all`, rename). If this
    // file is missing, the seam sits *before* the side effect and the whole case below is
    // being run against the wrong world.
    let landed = std::fs::read_to_string(&target).unwrap_or_else(|error| {
        panic!(
            "the kill landed after the tool returned, so the write has to be on disk at {}: \
             {error}",
            target.display()
        )
    });
    assert_eq!(
        landed, WRITTEN,
        "the effect that landed is the one the call asked for, in full — a partial file would \
         mean the seam sits inside `write_atomically` instead of after it"
    );
    let staging: Vec<String> = std::fs::read_dir(&workspace)
        .expect("read the workspace")
        .filter_map(|entry| entry.ok())
        .map(|entry| entry.file_name().to_string_lossy().to_string())
        .filter(|name| name.contains(".tmp-"))
        .collect();
    assert!(
        staging.is_empty(),
        "a published write leaves no staging file behind, so nothing here is a write still in \
         flight: {staging:?}"
    );

    // -- (2) nothing was lost: the dead epoch's records are on disk -------------------------
    let store = store(&root, 2);
    let events_before = store
        .read_all_events(SESSION, BRANCH)
        .expect("read the crashed turn");
    let started = events_before
        .iter()
        .find(|event| {
            event.category == Category::OperationTransition
                && event.payload["toState"] == json!("started")
        })
        .expect("a killed run leaves the `started` transition it had already committed");
    let operation_id = started.payload["operationId"]
        .as_str()
        .expect("the transition names its operation")
        .to_string();
    assert_eq!(
        started.identity.instance_epoch, 1,
        "the row belongs to the instance that died"
    );
    // The projection, not only the event: recovery selects operations from this table, so a
    // turn whose event survived while its row did not would be invisible to it.
    let operations = store
        .operations_for_turn(TURN)
        .expect("the dead turn's operations");
    assert_eq!(
        operations.len(),
        1,
        "one dispatched call, one operation: {operations:?}"
    );
    assert_eq!(operations[0].operation_id, operation_id);
    assert_eq!(
        operations[0].state,
        OperationState::Started,
        "the durable state is `started`, which is the input recovery reads"
    );
    let results_of_dead_instance = events_before
        .iter()
        .filter(|event| event.category == Category::ToolResult)
        .count();
    assert_eq!(
        results_of_dead_instance, 0,
        "the receipt never landed — that absence is what makes this an unknown outcome rather \
         than a committed success, and it is the half of the window the near-side test cannot \
         reach"
    );

    // -- (3) nothing was replayed: the restart hands it to a person -------------------------
    let recovery = pet_loop::recover(&store, &identity(2)).expect("recovery runs");
    assert_eq!(recovery.model_calls, 0, "a restart is not a model call");
    assert_eq!(
        recovery.tool_reruns, 0,
        "an operation whose side effect is unknown is never replayed — here a replay would \
         write the bytes a second time rather than merely waste a step"
    );
    assert_eq!(
        recovery.settled.len(),
        1,
        "one started operation, one resolution: {recovery:?}"
    );
    assert_eq!(
        recovery.settled[0].started_operations,
        vec![operation_id.clone()]
    );
    assert_eq!(
        recovery.settled[0].terminal_state,
        TerminalState::Failed,
        "a turn the process did not finish is settled as failed, not resumed"
    );

    let events = store.read_all_events(SESSION, BRANCH).expect("events");
    let unknown = events
        .iter()
        .find(|event| {
            event.category == Category::OperationTransition
                && event.payload["toState"] == json!("unknown")
                && event.identity.instance_epoch == 2
        })
        .expect("started -> unknown transition written by the restart");
    assert_eq!(unknown.payload["operationId"], json!(operation_id));
    assert_eq!(
        unknown.payload["fromState"],
        json!("started"),
        "the operation is resolved from the state it really was in"
    );
    assert_eq!(
        unknown.payload["reconcile"]["method"], "manual_required",
        "the store cannot tell `may have happened` from `did happen`, so a person decides"
    );
    assert_eq!(unknown.payload["reconcile"]["reconcileOwner"], "next_start");
    assert!(
        events.iter().all(|event| {
            !(event.category == Category::OperationTransition
                && event.payload["toState"] == json!("reconciled"))
        }),
        "recovery must not reconcile the unknown itself: the effect is on disk and only a \
         person who checks the workspace may close it"
    );
    // The projection follows the event: a row left at `started` would let a later pass resolve
    // the same operation twice.
    let operations = store
        .operations_for_turn(TURN)
        .expect("the recovered turn's operations");
    assert_eq!(
        operations[0].state,
        OperationState::Unknown,
        "the durable state moved with the transition"
    );

    // The restart's own result row is an audit statement, never a second receipt for the
    // tool's work: it says the outcome is unknown and pairs with nothing.
    let audit_only = events
        .iter()
        .find(|event| event.category == Category::ToolResult && event.identity.instance_epoch == 2)
        .expect("the restart records what it concluded about the result");
    assert_eq!(audit_only.payload["operationId"], json!(operation_id));
    assert_eq!(audit_only.payload["pairState"], json!("audit_only"));
    assert_eq!(
        serde_json::to_value(Outcome::OutcomeUnknown).expect("serializes"),
        json!("outcome_unknown"),
        "the enum this test reasons about is the string the record carries"
    );
    assert_eq!(audit_only.payload["outcome"], json!("outcome_unknown"));
    assert_eq!(
        audit_only.payload["executionQuiescent"],
        json!(false),
        "the process that ran the tool is the one that died, so it cannot attest the stop"
    );

    let terminal = events
        .iter()
        .find(|event| {
            event.category == Category::TurnTerminal && event.identity.instance_epoch == 2
        })
        .expect("a terminal for the crashed turn");
    assert_eq!(terminal.payload["terminalState"], json!("failed"));
    assert!(
        terminal.payload.get("usage").is_none(),
        "recovery cannot invent empty usage that would appear as zero spend: {}",
        terminal.payload
    );
    assert_eq!(
        terminal.payload["quiescence"]["executionQuiescent"],
        json!(false),
        "a dead process cannot attest that the operation stopped"
    );
    assert_eq!(
        terminal.payload["quiescence"]["sideEffectUnknown"],
        json!(true),
        "the terminal says out loud that a side effect is unresolved: {}",
        terminal.payload
    );
    assert!(
        terminal.payload["pendingItems"]
            .as_array()
            .map(|items| items.iter().any(|item| item
                .as_str()
                .is_some_and(|text| text.starts_with(&operation_id))))
            .unwrap_or(false),
        "the operation is named as owed to a person, not merely counted: {}",
        terminal.payload
    );

    // Windows refuses to delete a directory while a handle inside it is open, so the store has
    // to be dropped first: without this the test leaves a `%TEMP%` tree behind on every
    // *passing* run, which turns a green suite into a disk filler. The sibling near-side test
    // has the same leak, which is why its own scratch roots are still on this machine.
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}

fn harness_binary() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"))
}

fn sse(events: &[Value]) -> String {
    let mut body = String::new();
    for event in events {
        body.push_str("data: ");
        body.push_str(&serde_json::to_string(event).expect("event serializes"));
        body.push_str("\n\n");
    }
    body.push_str("data: [DONE]\n\n");
    body
}

fn write_call_stream(path: &str, content: &str) -> String {
    let arguments = json!({"path": path, "content": content}).to_string();
    sse(&[
        json!({
            "id": "chatcmpl-l2-after-effect",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {
                "role": "assistant",
                "tool_calls": [{
                    "index": 0,
                    "id": "call_l2_after_effect",
                    "type": "function",
                    "function": {"name": "fs_write", "arguments": arguments}
                }]
            }}]
        }),
        json!({
            "id": "chatcmpl-l2-after-effect",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 12, "total_tokens": 132}
        }),
    ])
}

fn text_stream(answer: &str) -> String {
    sse(&[
        json!({
            "id": "chatcmpl-l2-follow-up",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {
                "role": "assistant",
                "content": answer
            }}]
        }),
        json!({
            "id": "chatcmpl-l2-follow-up",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 120, "completion_tokens": 8, "total_tokens": 128}
        }),
    ])
}

fn read_http_request(mut stream: TcpStream) -> (TcpStream, String) {
    let mut buffer: Vec<u8> = Vec::new();
    let mut chunk = [0u8; 4096];
    let head_end = loop {
        if let Some(at) = buffer.windows(4).position(|window| window == b"\r\n\r\n") {
            break at + 4;
        }
        match stream.read(&mut chunk) {
            Ok(0) | Err(_) => return (stream, String::new()),
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
        if buffer.len() > 8 * 1024 * 1024 {
            return (stream, String::new());
        }
    };
    let head = String::from_utf8_lossy(&buffer[..head_end]).to_ascii_lowercase();
    let declared: usize = head
        .lines()
        .find_map(|line| line.strip_prefix("content-length:"))
        .and_then(|value| value.trim().parse().ok())
        .unwrap_or(0);
    while buffer.len() < head_end + declared {
        match stream.read(&mut chunk) {
            Ok(0) | Err(_) => break,
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
    }
    let body = String::from_utf8_lossy(&buffer[head_end..]).to_string();
    (stream, body)
}

/// A loopback OpenAI-compatible endpoint that answers the first request with the
/// `fs.write` call and holds the second request open until the test has killed the
/// harness. The second request is the proof the tool finished: the loop only sends it
/// after the write returned and its receipt was committed.
struct AfterEffectEndpoint {
    base_url: String,
    requests: Arc<AtomicUsize>,
    bodies: Arc<Mutex<Vec<Value>>>,
    second_request: mpsc::Receiver<()>,
    release: mpsc::Sender<()>,
    thread: Option<std::thread::JoinHandle<()>>,
}

impl AfterEffectEndpoint {
    fn start(path: &str, content: &str) -> AfterEffectEndpoint {
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let address = listener.local_addr().expect("loopback address");
        let requests = Arc::new(AtomicUsize::new(0));
        let bodies = Arc::new(Mutex::new(Vec::new()));
        let (second_tx, second_rx) = mpsc::channel();
        let (release_tx, release_rx) = mpsc::channel::<()>();
        let answer = write_call_stream(path, content);
        let counted = Arc::clone(&requests);
        let recorded = Arc::clone(&bodies);
        let thread = std::thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(stream) = stream else { break };
                let (mut stream, body) = read_http_request(stream);
                let index = counted.fetch_add(1, Ordering::SeqCst);
                recorded
                    .lock()
                    .expect("bodies")
                    .push(serde_json::from_str(&body).unwrap_or(Value::Null));
                if index == 0 {
                    let response = format!(
                        "HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n\
                         content-length: {}\r\nconnection: close\r\n\r\n{answer}",
                        answer.len()
                    );
                    let _ = stream.write_all(response.as_bytes());
                    let _ = stream.flush();
                    continue;
                }
                let _ = second_tx.send(());
                let _ = release_rx.recv_timeout(Duration::from_secs(120));
                return;
            }
        });
        AfterEffectEndpoint {
            base_url: format!("http://{address}/v1"),
            requests,
            bodies,
            second_request: second_rx,
            release: release_tx,
            thread: Some(thread),
        }
    }

    fn bodies(&self) -> Vec<Value> {
        self.bodies.lock().expect("bodies").clone()
    }

    fn release_and_join(&mut self) {
        let _ = self.release.send(());
        if let Some(thread) = self.thread.take() {
            let _ = thread.join();
        }
    }
}

struct TextEndpoint {
    base_url: String,
    requests: Arc<AtomicUsize>,
}

impl TextEndpoint {
    fn start(answer: &str) -> TextEndpoint {
        let listener = TcpListener::bind("127.0.0.1:0").expect("bind loopback");
        let address = listener.local_addr().expect("loopback address");
        let requests = Arc::new(AtomicUsize::new(0));
        let counted = Arc::clone(&requests);
        let answer = text_stream(answer);
        std::thread::spawn(move || {
            if let Ok((stream, _)) = listener.accept() {
                let (mut stream, _body) = read_http_request(stream);
                counted.fetch_add(1, Ordering::SeqCst);
                let response = format!(
                    "HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n\
                     content-length: {}\r\nconnection: close\r\n\r\n{answer}",
                    answer.len()
                );
                let _ = stream.write_all(response.as_bytes());
                let _ = stream.flush();
            }
        });
        TextEndpoint {
            base_url: format!("http://{address}/v1"),
            requests,
        }
    }
}

fn run_command(store: &Path, workspace: &Path, endpoint: &str, task: &Path) -> Command {
    let mut command = Command::new(harness_binary());
    command
        .arg("run")
        .arg("--root")
        .arg(store)
        .arg("--workspace")
        .arg(workspace)
        .arg("--profile")
        .arg(PROCESS_PROFILE)
        .arg("--provider")
        .arg("openai")
        .arg("--model")
        .arg("loopback-model")
        .arg("--base-url")
        .arg(endpoint)
        .arg("--auth-mode")
        .arg("none")
        .arg("--context-window")
        .arg("32768")
        .arg("--max-output-tokens")
        .arg("4096")
        .arg("--max-requests")
        .arg("4")
        .arg("--approval")
        .arg("allow")
        .arg("--exec-tier")
        .arg("workspace")
        .arg("--task")
        .arg(task);
    command
}

fn doctor_report(store: &Path, workspace: &Path) -> Value {
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        let output = Command::new(harness_binary())
            .arg("doctor")
            .arg("--root")
            .arg(store)
            .arg("--workspace")
            .arg(workspace)
            .arg("--profile")
            .arg(PROCESS_PROFILE)
            .output()
            .expect("run pet-harness doctor");
        let stdout = String::from_utf8_lossy(&output.stdout);
        let stderr = String::from_utf8_lossy(&output.stderr);
        let report: Value = serde_json::from_str(&stdout).unwrap_or_else(|error| {
            panic!("doctor printed no JSON ({error}): stdout={stdout} stderr={stderr}")
        });
        if report["ok"] == json!(true) {
            return report;
        }
        if report["code"] == json!("lease_held") && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(50));
            continue;
        }
        panic!("doctor failed: {report}\nstderr: {stderr}");
    }
}

fn staging_files(workspace: &Path) -> Vec<String> {
    std::fs::read_dir(workspace)
        .expect("read the workspace")
        .filter_map(|entry| entry.ok())
        .map(|entry| entry.file_name().to_string_lossy().to_string())
        .filter(|name| name.contains(".tmp-"))
        .collect()
}

/// The production path, at process level: a real `pet-harness run` talks to a loopback
/// OpenAI-compatible endpoint, executes `fs.write`, commits its receipt and sends the next
/// model request. The test kills the process while that request waits, then starts a
/// second real `pet-harness` process on the same store/session/workspace.
#[test]
fn a_real_pet_harness_killed_after_the_write_finished_recovers_the_same_session_without_a_second_write(
) {
    let root = temp_root("real-process");
    let store_root = root.join("store");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let target = workspace.join("written.txt");
    let task = root.join("task.json");
    std::fs::write(
        &task,
        serde_json::to_string_pretty(&json!({
            "text": "write written.txt and then wait for the next answer",
            "sessionId": PROCESS_SESSION,
            "branchId": PROCESS_BRANCH,
            "submissionId": PROCESS_SUBMISSION,
        }))
        .expect("task json"),
    )
    .expect("task file");

    let mut endpoint = AfterEffectEndpoint::start(&display(&target), WRITTEN);
    let stderr_path = root.join("run.err");
    let mut child = run_command(&store_root, &workspace, &endpoint.base_url, &task)
        .stdout(Stdio::null())
        .stderr(Stdio::from(
            std::fs::File::create(&stderr_path).expect("stderr file"),
        ))
        .spawn()
        .expect("spawn pet-harness run");

    if endpoint
        .second_request
        .recv_timeout(Duration::from_secs(120))
        .is_err()
    {
        let status = child.try_wait().ok().flatten();
        let _ = child.kill();
        let _ = child.wait();
        let error = std::fs::read_to_string(&stderr_path).unwrap_or_default();
        panic!(
            "pet-harness never reached the request after the write (status {status:?}):\n{error}"
        );
    }
    assert!(
        child.try_wait().expect("poll the child").is_none(),
        "the harness must still be alive while the second request waits"
    );
    assert_eq!(
        endpoint.requests.load(Ordering::SeqCst),
        2,
        "the tool round is two requests: the tool call and the follow-up"
    );

    // -- (1) the write finished and published before the kill ----------------------------
    let landed =
        std::fs::read_to_string(&target).expect("the write must have landed before the kill");
    assert_eq!(landed, WRITTEN);
    let modified_before = std::fs::metadata(&target)
        .expect("metadata")
        .modified()
        .expect("modified time");
    assert!(staging_files(&workspace).is_empty());
    let bodies = endpoint.bodies();
    let second = bodies.get(1).expect("the second request body");
    let messages = second["messages"].as_array().expect("messages");
    assert!(
        messages
            .iter()
            .any(|message| message["role"] == json!("tool")),
        "the request after the write carries the tool result: {second}"
    );
    assert!(
        messages.iter().any(|message| {
            message["role"] == json!("assistant") && message["tool_calls"].is_array()
        }),
        "the tool call is part of the round: {second}"
    );

    child.kill().expect("kill the harness after the write");
    let status = child.wait().expect("reap the harness");
    assert!(
        !status.success(),
        "the probe has to end in a kill, not a clean exit: {status:?}"
    );
    endpoint.release_and_join();

    // -- (2) a second real process recovers the same store through Harness::open ----------
    let report = doctor_report(&store_root, &workspace);
    assert_eq!(report["ok"], json!(true), "{report}");
    let recovery = &report["recovery"];
    assert_eq!(
        recovery["modelCalls"],
        json!(0),
        "recovery must not call a model: {report}"
    );
    assert_eq!(
        recovery["toolReruns"],
        json!(0),
        "recovery must not re-run the write: {report}"
    );
    let settled = recovery["settled"].as_array().expect("settled turns");
    assert_eq!(settled.len(), 1, "{report}");
    assert_eq!(settled[0]["terminalState"], json!("failed"), "{report}");
    assert_eq!(
        settled[0]["reasonCodes"][0]["code"],
        json!("interrupted_by_restart"),
        "{report}"
    );
    assert_eq!(
        settled[0]["startedOperations"],
        json!([]),
        "the write's receipt was committed, so no operation was left started: {report}"
    );
    assert_eq!(settled[0]["modelCalls"], json!(0), "{report}");
    assert_eq!(settled[0]["toolReruns"], json!(0), "{report}");
    let audit = report["recoveryAuditLog"].as_array().expect("audit log");
    let settled_audits: Vec<_> = audit
        .iter()
        .filter(|entry| entry["kind"] == "turn_settled")
        .collect();
    assert_eq!(settled_audits.len(), 1, "one recovery audit row: {report}");
    assert_eq!(
        settled_audits[0]["detail"]["startedOperations"],
        json!(0),
        "{report}"
    );
    assert_eq!(
        settled_audits[0]["detail"]["owedToPerson"],
        json!(0),
        "{report}"
    );
    assert_eq!(
        settled_audits[0]["detail"]["machineReconciled"],
        json!(0),
        "{report}"
    );

    // Recovery itself left the file alone.
    assert_eq!(
        std::fs::read_to_string(&target).expect("the file after recovery"),
        WRITTEN
    );
    assert_eq!(
        std::fs::metadata(&target)
            .expect("metadata")
            .modified()
            .expect("modified time"),
        modified_before,
        "recovery must not touch the bytes the dead process published"
    );
    assert!(staging_files(&workspace).is_empty());

    // -- (3) the durable record: one write, one receipt, clear event ownership -----------
    let store = Store::open(StoreOptions::new(
        &store_root,
        PROCESS_PROFILE,
        "instance:l2-reader-1",
        1,
    ))
    .expect("store opens");
    let events = store
        .read_all_events(PROCESS_SESSION, PROCESS_BRANCH)
        .expect("events");
    let turn_id = events
        .iter()
        .find_map(|event| event.identity.turn_id.clone())
        .expect("the crashed turn id");
    let results: Vec<_> = events
        .iter()
        .filter(|event| {
            event.category == Category::ToolResult
                && event.identity.turn_id.as_deref() == Some(turn_id.as_str())
        })
        .collect();
    assert_eq!(results.len(), 1, "one tool call, one result: {results:?}");
    let dead_result = results[0];
    let operation_id = dead_result.payload["operationId"]
        .as_str()
        .expect("operation id")
        .to_string();
    assert_eq!(dead_result.payload["outcome"], json!("succeeded"));
    assert_eq!(dead_result.payload["pairState"], json!("paired"));
    let dead_epoch = dead_result.identity.instance_epoch;
    let dead_instance = dead_result.identity.instance_id.clone();
    let calls = events
        .iter()
        .filter(|event| {
            event.category == Category::ToolCall
                && event.identity.turn_id.as_deref() == Some(turn_id.as_str())
        })
        .count();
    assert_eq!(calls, 1, "one fs.write call was dispatched: {events:?}");
    let started: Vec<_> = events
        .iter()
        .filter(|event| {
            event.category == Category::OperationTransition
                && event.identity.turn_id.as_deref() == Some(turn_id.as_str())
                && event.payload["toState"] == json!("started")
        })
        .collect();
    assert_eq!(started.len(), 1, "the execute barrier was crossed once");
    assert_eq!(started[0].identity.instance_epoch, dead_epoch);
    assert_eq!(started[0].payload["operationId"], json!(operation_id));
    let operations = store.operations_for_turn(&turn_id).expect("operations");
    assert_eq!(operations.len(), 1, "one operation: {operations:?}");
    assert_eq!(operations[0].operation_id, operation_id);
    assert_eq!(
        operations[0].state,
        OperationState::Committed,
        "the write's receipt was durable before the kill"
    );
    assert!(
        events
            .iter()
            .all(|event| !(event.category == Category::OperationTransition
                && matches!(
                    event.payload["toState"].as_str(),
                    Some("unknown" | "reconciled")
                ))),
        "a committed operation needs no unknown/reconciled recovery transition"
    );

    let terminal = events
        .iter()
        .find(|event| {
            event.category == Category::TurnTerminal
                && event.identity.turn_id.as_deref() == Some(turn_id.as_str())
        })
        .expect("the recovery terminal");
    let recovery_epoch = terminal.identity.instance_epoch;
    let recovery_instance = terminal.identity.instance_id.clone();
    assert!(
        recovery_epoch > dead_epoch,
        "recovery is filed under the observing epoch: dead={dead_epoch} recovery={recovery_epoch}"
    );
    assert_ne!(
        recovery_instance, dead_instance,
        "recovery events belong to the restarted process"
    );
    assert_eq!(terminal.identity.session_id, PROCESS_SESSION);
    assert_eq!(terminal.identity.branch_id, PROCESS_BRANCH);
    assert_eq!(terminal.payload["terminalState"], json!("failed"));
    assert_eq!(
        terminal.payload["reasonCodes"][0]["code"],
        json!("interrupted_by_restart")
    );
    assert_eq!(
        terminal.payload["quiescence"]["sideEffectUnknown"],
        json!(false)
    );
    assert!(
        terminal.payload.get("pendingItems").is_none(),
        "nothing is owed to a person for a committed write: {}",
        terminal.payload
    );
    assert!(
        terminal
            .event_id
            .starts_with(&format!("event:recovery-{recovery_epoch}-")),
        "the recovery record names the epoch that wrote it: {}",
        terminal.event_id
    );

    let delivery = events
        .iter()
        .find(|event| {
            event.category == Category::Delivery && event.identity.instance_epoch == recovery_epoch
        })
        .expect("the recovery settlement receipt");
    assert_eq!(delivery.identity.instance_id, recovery_instance);
    assert_eq!(delivery.identity.turn_id.as_deref(), Some(turn_id.as_str()));
    assert_eq!(delivery.payload["partial"], json!(true));
    let digest = delivery.payload["contentDigest"]
        .as_str()
        .expect("settlement digest");
    assert_eq!(delivery.payload["contentRef"]["digest"], json!(digest));
    let settlement: Value = serde_json::from_slice(
        &store
            .get_blob(digest)
            .expect("the settlement receipt blob is readable"),
    )
    .expect("settlement json");
    assert_eq!(settlement["turnId"], json!(turn_id));
    assert_eq!(settlement["modelCallsOnRecovery"], json!(0));
    assert_eq!(settlement["toolRerunsOnRecovery"], json!(0));
    assert_eq!(settlement["reconcileState"], json!("none"));
    assert_eq!(settlement["startedOperations"], json!([]));
    assert_eq!(settlement["machineReconciled"], json!([]));
    assert_eq!(settlement["newSubmissionRequired"], json!(true));
    drop(store);

    // -- (4) the same session continues; the old write is still exactly once -------------
    let follow_up_task = root.join("follow-up.json");
    std::fs::write(
        &follow_up_task,
        serde_json::to_string_pretty(&json!({
            "text": "confirm the session still works",
            "sessionId": PROCESS_SESSION,
            "branchId": PROCESS_BRANCH,
            "submissionId": FOLLOW_UP_SUBMISSION,
        }))
        .expect("follow-up json"),
    )
    .expect("follow-up task file");
    let text_endpoint = TextEndpoint::start("the session continues after recovery");
    let output = run_command(
        &store_root,
        &workspace,
        &text_endpoint.base_url,
        &follow_up_task,
    )
    .output()
    .expect("run the follow-up turn");
    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert_eq!(
        output.status.code(),
        Some(5),
        "a follow-up answer is delivered unverified: stdout={stdout} stderr={stderr}"
    );
    let summary: Value = serde_json::from_str(&stdout)
        .unwrap_or_else(|error| panic!("no summary: {error}\n{stdout}\n{stderr}"));
    assert_eq!(summary["modelCalls"], json!(1), "{summary}");
    assert_eq!(
        summary["toolExecutions"],
        json!(0),
        "the follow-up runs no tool: {summary}"
    );
    assert_eq!(text_endpoint.requests.load(Ordering::SeqCst), 1);
    assert_eq!(
        std::fs::read_to_string(&target).expect("the file after the follow-up"),
        WRITTEN
    );
    assert_eq!(
        std::fs::metadata(&target)
            .expect("metadata")
            .modified()
            .expect("modified time"),
        modified_before,
        "no later process rewrote the file"
    );
    assert!(staging_files(&workspace).is_empty());

    let store = Store::open(StoreOptions::new(
        &store_root,
        PROCESS_PROFILE,
        "instance:l2-reader-2",
        1,
    ))
    .expect("store opens");
    let after = store
        .read_all_events(PROCESS_SESSION, PROCESS_BRANCH)
        .expect("events");
    let old_turn_before = events
        .iter()
        .filter(|event| event.identity.turn_id.as_deref() == Some(turn_id.as_str()))
        .count();
    let old_turn_after = after
        .iter()
        .filter(|event| event.identity.turn_id.as_deref() == Some(turn_id.as_str()))
        .count();
    assert_eq!(
        old_turn_after, old_turn_before,
        "the follow-up start appended nothing to the recovered turn"
    );
    assert_eq!(
        after
            .iter()
            .filter(|event| {
                event.category == Category::ToolResult
                    && event.identity.turn_id.as_deref() == Some(turn_id.as_str())
            })
            .count(),
        1,
        "still exactly one tool result for the old turn"
    );
    assert_eq!(
        store.operations_for_turn(&turn_id).expect("operations")[0].state,
        OperationState::Committed
    );
    let settled_audits = store
        .audit_log(100)
        .expect("audit log")
        .into_iter()
        .filter(|entry| entry.kind == "turn_settled")
        .count();
    assert_eq!(
        settled_audits, 1,
        "a second start did not settle the same turn again"
    );
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}
