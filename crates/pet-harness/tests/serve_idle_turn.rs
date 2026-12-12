//! What silence between frames means, and what a turn gets when its connection ends.
//!
//! SERVE-INCIDENT-20261212 measured both halves: `partialFrameTimeoutMs` was applied to
//! the wait for the *next* frame, so a client that was thinking for 30 s was closed as
//! `framing_incomplete`; `serve --stdio` then returned 0 with the running turn left
//! unterminated — no `turn_terminal`, empty stderr, and the client kept showing a turn
//! that no longer had a process behind it.
//!
//! F8 is about an **unterminated line** ("未终止的行永不执行"), not about a quiet peer.
//! These two cases pin both sides of that distinction: silence leaves the turn alone,
//! and a real disconnect leaves a terminal plus one readable line on stderr.

use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, ChildStdout, Command, Stdio};
use std::sync::Arc;
use std::time::{Duration, Instant};

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::Identity;
use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
use pet_rpc::Backend;
use serde_json::{json, Value};
use tokio::io::{
    AsyncBufReadExt, AsyncWriteExt, BufReader as AsyncBufReader, DuplexStream, Lines, ReadHalf,
    WriteHalf,
};
const WAIT: Duration = Duration::from_secs(20);

/// The deadline under test. Small enough for a suite, and never the number that
/// matters: the bug was "silence counts as a half frame", not "30 000 is the wrong 30 000".
const PARTIAL_FRAME_TIMEOUT_MS: u64 = 150;

struct TestRoot(PathBuf);

impl TestRoot {
    fn new(label: &str) -> TestRoot {
        let root = std::env::temp_dir().join(format!(
            "pet-serve-idle-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(root.join("workspace")).expect("workspace");
        TestRoot(root)
    }

    fn store(&self) -> PathBuf {
        self.0.join("store")
    }
}

impl Drop for TestRoot {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

// ---------------------------------------------------------------------------
// In process: silence is not a framing condition
// ---------------------------------------------------------------------------

struct Fixture {
    harness: Arc<Harness>,
    _root: TestRoot,
    identity: Identity,
}

impl Fixture {
    fn new(delay: Duration) -> Fixture {
        let root = TestRoot::new("silence");
        let workspace = root.0.join("workspace");
        let mut late = ScriptedTurn::text("the turn finished after the silence");
        late.delay_ms = Some(delay.as_millis() as u64);
        let provider = ScriptedProvider::new(Script::new(vec![late]));
        let mut config = HarnessConfig::new(root.store(), workspace);
        config.workspace_id = "workspace:serve-idle".into();
        config.limits.partial_frame_timeout_ms = PARTIAL_FRAME_TIMEOUT_MS;
        let harness = Arc::new(
            Harness::open(config)
                .expect("harness")
                .with_workflow(ApprovalPolicy::Allow)
                .with_provider(Arc::new(provider)),
        );
        let mut identity = harness.instance_identity();
        identity.session_id = "session:serve-idle".into();
        identity.branch_id = "branch:main".into();
        Fixture {
            harness,
            _root: root,
            identity,
        }
    }

    async fn client(&self) -> Client {
        let server = pet_rpc::Server::new(Arc::clone(&self.harness) as Arc<dyn pet_rpc::Backend>);
        self.harness.attach_fanout(server.clone());
        let (client, peer) = tokio::io::duplex(65536);
        let task = tokio::spawn(pet_rpc::server::serve_stream(server, peer));
        let (reader, writer) = tokio::io::split(client);
        let mut client = Client {
            task,
            lines: AsyncBufReader::new(reader).lines(),
            writer,
        };
        client
            .call(
                1,
                "hello",
                json!({
                    "protocolVersion": "ipc/1",
                    "minProtocolVersion": "ipc/1",
                    "clientKind": "test",
                    "clientVersion": "serve-idle-turn",
                    "transport": "windows-named-pipe",
                    "features": [],
                }),
            )
            .await;
        client
            .call(
                2,
                "session.attach",
                json!({
                    "identity": self.identity.to_value(),
                    "cursor": {
                        "mode": "resume",
                        "instanceId": self.identity.instance_id,
                        "instanceEpoch": self.identity.instance_epoch,
                        "sequence": 0,
                    },
                    "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
                }),
            )
            .await;
        client
    }

    fn submit(&self, submission: &str) -> String {
        let payload = json!({"text": "keep working while the client says nothing"});
        let receipt = self
            .harness
            .accept(&self.identity, submission, &payload, None)
            .expect("accepted");
        self.harness
            .start_turn(&self.identity, receipt.receipt(), submission, &payload)
            .expect("started")
            .expect("the turn owns the submission")
    }
}

struct Client {
    task: tokio::task::JoinHandle<std::io::Result<()>>,
    lines: Lines<AsyncBufReader<ReadHalf<DuplexStream>>>,
    writer: WriteHalf<DuplexStream>,
}

impl Drop for Client {
    fn drop(&mut self) {
        self.task.abort();
    }
}

impl Client {
    async fn next(&mut self) -> Value {
        let line = tokio::time::timeout(WAIT, self.lines.next_line())
            .await
            .expect("RPC frame deadline")
            .unwrap_or_else(|error| panic!("the connection ended: {error}"))
            .expect("connection stays open");
        serde_json::from_str(&line).expect("frame is JSON")
    }

    async fn call(&mut self, id: u64, method: &str, params: Value) -> Value {
        let frame = self.response(id, method, params).await;
        assert!(frame.get("error").is_none(), "{frame}");
        frame["result"].clone()
    }

    async fn response(&mut self, id: u64, method: &str, params: Value) -> Value {
        self.writer
            .write_all(
                format!(
                    "{}\n",
                    json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params})
                )
                .as_bytes(),
            )
            .await
            .expect("write frame");
        loop {
            let frame = self.next().await;
            if frame.get("id") == Some(&json!(id)) {
                return frame;
            }
            // A fault frame carries `id: null` and means the connection is closing.
            if frame.get("error").is_some() {
                panic!("the server faulted instead of answering {method}: {frame}");
            }
        }
    }

    async fn terminal(&mut self, turn: &str) -> Value {
        loop {
            let frame = self.next().await;
            if frame.get("error").is_some() {
                panic!("the server faulted while the turn was running: {frame}");
            }
            let envelope = &frame["params"]["envelope"];
            if envelope["category"] == "turn_terminal" && envelope["identity"]["turnId"] == turn {
                return envelope.clone();
            }
        }
    }
}

/// A client that says nothing for longer than `partialFrameTimeoutMs` is still a
/// client: the turn it submitted keeps running, its next frame is answered, and the
/// turn reaches its own terminal.
#[tokio::test(flavor = "multi_thread")]
async fn silence_between_frames_does_not_end_a_running_turn() {
    let fixture = Fixture::new(Duration::from_millis(1_500));
    let mut client = fixture.client().await;
    let turn = fixture.submit("submission:serve-idle");

    // Three times the deadline with nothing on the wire. The turn is inside its model
    // call the whole time, which is exactly the incident's shape.
    tokio::time::sleep(Duration::from_millis(3 * PARTIAL_FRAME_TIMEOUT_MS)).await;

    // Still a client: one read-only frame is answered on the same connection.
    let pong = client.call(3, "ping", json!({})).await;
    assert_eq!(pong["kind"], "ping", "{pong}");

    let terminal = client.terminal(&turn).await;
    assert_eq!(
        terminal["payload"]["terminalState"], "delivered_unverified",
        "a turn that nobody interrupted keeps its own outcome: {terminal}"
    );
    let reasons = terminal["payload"]["reasonCodes"]
        .as_array()
        .cloned()
        .unwrap_or_default();
    assert!(
        !serde_json::to_string(&reasons)
            .unwrap_or_default()
            .contains("interrupted_by_restart"),
        "silence is not an interruption: {terminal}"
    );

    // Nothing was left open in the store either.
    assert_eq!(
        fixture
            .harness
            .store()
            .unterminated_turns()
            .expect("store reads")
            .len(),
        0
    );
}

// ---------------------------------------------------------------------------
// Process: a real disconnect leaves a terminal and a diagnosis
// ---------------------------------------------------------------------------

struct Served {
    child: Child,
    stdin: Option<ChildStdin>,
    stdout: BufReader<ChildStdout>,
}

impl Served {
    fn start(root: &TestRoot) -> Served {
        let script = root.0.join("script.json");
        // A slow first delta and no tool call: the turn is in flight for seconds, and a
        // settlement has no operation to reconcile — so the reason code is the cause
        // itself, which is what the assertion below reads.
        let body = json!({
            "providerId": "test-scripted",
            "modelId": "test-model",
            "limits": {"contextWindow": 131072, "maxOutputTokens": 8192},
            "turns": [{"text": "an answer nobody stayed to read", "delayMs": 6000}],
        });
        std::fs::write(
            &script,
            serde_json::to_string_pretty(&body).expect("script"),
        )
        .expect("script");
        let mut child = Command::new(env!("CARGO_BIN_EXE_pet-harness"))
            .arg("serve")
            .arg("--stdio")
            .arg("--root")
            .arg(root.store())
            .arg("--workspace")
            .arg(root.0.join("workspace"))
            .arg("--script")
            .arg(&script)
            .arg("--profile")
            .arg("profile:serve-idle")
            .arg("--workspace-id")
            .arg("workspace:serve-idle")
            .arg("--approval")
            .arg("allow")
            .arg("--max-requests")
            .arg("4")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .expect("spawn pet-harness serve --stdio");
        let stdin = child.stdin.take().expect("stdin");
        let stdout = BufReader::new(child.stdout.take().expect("stdout"));
        Served {
            child,
            stdin: Some(stdin),
            stdout,
        }
    }

    fn send(&mut self, frame: &Value) {
        let stdin = self.stdin.as_mut().expect("stdin is open");
        stdin
            .write_all(format!("{frame}\n").as_bytes())
            .expect("write frame");
        stdin.flush().expect("flush frame");
    }

    fn next_frame(&mut self) -> Value {
        let mut line = String::new();
        self.stdout.read_line(&mut line).expect("read frame");
        serde_json::from_str(line.trim())
            .unwrap_or_else(|error| panic!("frame is not JSON ({error}): {line:?}"))
    }

    /// `Some(code)` when the process exited within the budget.
    fn wait_for_exit(&mut self, budget: Duration) -> Option<i32> {
        let deadline = Instant::now() + budget;
        loop {
            match self.child.try_wait().expect("try_wait") {
                Some(status) => return Some(status.code().unwrap_or(-1)),
                None if Instant::now() >= deadline => return None,
                None => std::thread::sleep(Duration::from_millis(25)),
            }
        }
    }
}

impl Drop for Served {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn hello_frame() -> Value {
    json!({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "hello",
        "params": {
            "protocolVersion": "ipc/1",
            "minProtocolVersion": "ipc/1",
            "clientKind": "test",
            "clientVersion": "serve-idle-turn",
            "features": [],
            "expectInstance": null,
            "endpointToken": null,
            "transport": {"kind": "stdio"},
        },
    })
}

/// True once the turn exists in the store, i.e. the client's submit was accepted and
/// the model call is what is keeping it open.
fn turn_is_running(store: &Path) -> bool {
    let db = pet_store::schema::db_path(store);
    if !db.is_file() {
        return false;
    }
    let Ok(connection) = rusqlite::Connection::open(&db) else {
        return false;
    };
    connection
        .query_row(
            "SELECT COUNT(*) FROM turns WHERE terminal_state IS NULL",
            [],
            |row| row.get::<_, i64>(0),
        )
        .map(|count| count > 0)
        .unwrap_or(false)
}

fn wait_for_running_turn(store: &Path) {
    let deadline = Instant::now() + Duration::from_secs(20);
    while Instant::now() < deadline {
        if turn_is_running(store) {
            return;
        }
        std::thread::sleep(Duration::from_millis(25));
    }
    panic!("the turn never reached the store, so nothing was running to disconnect from");
}

/// A turn is running, the connection really ends (stdin closed), and the process
/// leaves. It must leave the turn **sealed** and say so: a `turn_terminal` of the
/// kind a restart would have written, and one line on stderr naming the count.
#[test]
fn a_turn_running_when_stdio_disconnects_is_settled_and_reported() {
    let root = TestRoot::new("disconnect");
    let mut served = Served::start(&root);

    served.send(&hello_frame());
    let hello = served.next_frame();
    let result = hello["result"].clone();
    let instance = result["instanceId"]
        .as_str()
        .expect("instanceId")
        .to_string();
    let epoch = result["instanceEpoch"].as_u64().expect("instanceEpoch");
    let profile = result["profileId"].as_str().expect("profileId").to_string();
    let backend = result["backendId"].as_str().expect("backendId").to_string();
    let identity = json!({
        "profileId": profile,
        "instanceId": instance,
        "instanceEpoch": epoch,
        "backendId": backend,
        "sessionId": "session:serve-idle",
        "branchId": "branch:main",
    });

    served.send(&json!({
        "jsonrpc": "2.0",
        "id": 2,
        "method": "session.attach",
        "params": {
            "identity": identity,
            "cursor": {"mode": "live_only", "instanceId": instance, "instanceEpoch": epoch, "sequence": 0},
            "subscription": {"wantDisplay": false, "streams": []},
        },
    }));
    let attach = served.next_frame();
    assert_eq!(attach["result"]["kind"], "attach", "{attach}");

    served.send(&json!({
        "jsonrpc": "2.0",
        "id": 3,
        "method": "session.submit",
        "params": {
            "identity": identity,
            "submission": {
                "submissionId": "submission:serve-idle",
                "payload": {"text": "answer late, the client will be gone", "intentKind": "user_message", "sourceKind": "ui"},
            },
        },
    }));
    let submit = served.next_frame();
    let turn = submit["result"]["receipt"]["turnId"]
        .as_str()
        .expect("the receipt names the turn")
        .to_string();

    wait_for_running_turn(&root.store());
    // The real disconnect: the peer closes its end while the turn is in its model call.
    drop(served.stdin.take());

    let exit = served
        .wait_for_exit(Duration::from_secs(20))
        .expect("serve exits when its connection ends");
    assert_eq!(
        exit, 0,
        "a connection that ended cleanly is not a serve failure"
    );

    let mut stderr = String::new();
    {
        use std::io::Read;
        let mut pipe = served.child.stderr.take().expect("stderr");
        pipe.read_to_string(&mut stderr).expect("read stderr");
    }

    // The store first: the fact the client would have lost is the terminal itself.
    let db = pet_store::schema::db_path(&root.store());
    let connection = rusqlite::Connection::open(&db).expect("store readable");
    let (state, terminal_at): (Option<String>, Option<String>) = connection
        .query_row(
            "SELECT terminal_state, terminal_at FROM turns WHERE turn_id = ?1",
            [&turn],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .expect("the turn row");
    assert_eq!(
        state.as_deref(),
        Some("failed"),
        "a turn whose connection ended is settled as failed, not left open; stderr was:\n{stderr}"
    );
    assert!(
        terminal_at.is_some(),
        "the projection must carry its timestamp"
    );

    let envelope: String = connection
        .query_row(
            "SELECT envelope FROM events WHERE category = 'turn_terminal' AND turn_id = ?1",
            [&turn],
            |row| row.get(0),
        )
        .expect("a durable turn_terminal");
    let envelope: Value = serde_json::from_str(&envelope).expect("envelope is JSON");
    let payload = &envelope["payload"];
    assert_eq!(payload["terminalState"], "failed", "{payload}");
    assert_eq!(
        payload["reasonCodes"][0]["code"], "interrupted_by_restart",
        "the code a restart would have written, now written by the process that owns it: {payload}"
    );
    assert!(
        payload["reasonCodes"][0]["detail"]
            .as_str()
            .is_some_and(|detail| detail.contains("connection ended")),
        "the detail must name the cause it actually saw: {payload}"
    );

    // Then the diagnosis: a sealed turn with nothing on stderr is still a silent exit.
    assert!(
        stderr.contains("the connection ended while 1 turn(s) were running"),
        "the process must say what it did with the running turn; stderr was:\n{stderr}"
    );
    assert!(
        stderr.contains(&turn),
        "the line must name the turn it settled; stderr was:\n{stderr}"
    );
}
