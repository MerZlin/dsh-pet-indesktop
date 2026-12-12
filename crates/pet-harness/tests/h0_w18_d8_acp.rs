//! D8: a real external ACP client drives `pet-harness acp --stdio`.
//!
//! The client here is deliberately written against the wire only — spawn the binary, write
//! newline-delimited JSON-RPC, read newline-delimited JSON-RPC — so nothing in the test shares a
//! Rust type with the gateway. What it pins is what §9.2-a and the D8 criteria ask for:
//!
//! * a complete task chain over ACP (`initialize` → `session/new` → `session/prompt` with real
//!   streamed `session/update` notifications → `end_turn`), on the harness's own store/provider;
//! * **a reconnect does not replay side effects**: the same `_meta.submissionId` twice is
//!   answered from the record, and the scripted model is not called a second time (proved by the
//!   *next* prompt still getting the second scripted turn);
//! * **unsupported is said out loud**: an image block, `fs/*`, and an unknown session all come
//!   back as explicit refusals carrying `data.unsupported` — never as a simulated success;
//! * approval requests travel ACP's way (`session/request_permission`) and a refusal is a refusal;
//! * `session/cancel` stops a running turn, and detaching does not.

use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, ChildStdin, Command, Stdio};
use std::sync::mpsc::{channel, Receiver};
use std::time::Duration;

use serde_json::{json, Value};

use pet_providers::{Script, ScriptedToolCall, ScriptedTurn};

fn binary() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"))
}

fn temp_dir(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-harness-acp-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(dir.join("workspace")).expect("temp dir");
    dir
}

fn write_script(root: &Path, turns: Vec<ScriptedTurn>) -> PathBuf {
    let path = root.join("script.json");
    let script = Script::new(turns);
    std::fs::write(&path, script.to_json()).expect("script file");
    path
}

/// A minimal ACP client: one line out, one line in, and a notification buffer.
struct Client {
    child: Child,
    stdin: ChildStdin,
    lines: Receiver<String>,
    diagnostics: Receiver<String>,
    seen: Vec<Value>,
    next_id: u64,
}

impl Client {
    fn spawn(root: &Path, script: &Path, approval: &str) -> Client {
        let mut child = Command::new(binary())
            .arg("acp")
            .arg("--stdio")
            .arg("--root")
            .arg(root)
            .arg("--workspace")
            .arg(root.join("workspace"))
            .arg("--script")
            .arg(script)
            .arg("--approval")
            .arg(approval)
            .env("PET_TEST_STOP_BOUNDARY", root.join("stop-boundaries"))
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .expect("the gateway starts");
        let stdin = child.stdin.take().expect("stdin");
        let stdout = child.stdout.take().expect("stdout");
        let stderr = child.stderr.take().expect("stderr");
        let (line_tx, lines) = channel();
        std::thread::spawn(move || {
            let reader = BufReader::new(stdout);
            for line in reader.lines() {
                match line {
                    Ok(line) if !line.trim().is_empty() => {
                        if line_tx.send(line).is_err() {
                            break;
                        }
                    }
                    Ok(_) => {}
                    Err(_) => break,
                }
            }
        });
        let (note_tx, diagnostics) = channel();
        std::thread::spawn(move || {
            let reader = BufReader::new(stderr);
            for line in reader.lines().map_while(Result::ok) {
                if note_tx.send(line).is_err() {
                    break;
                }
            }
        });
        Client {
            child,
            stdin,
            lines,
            diagnostics,
            seen: Vec::new(),
            next_id: 1,
        }
    }

    fn send(&mut self, message: Value) {
        let mut line = message.to_string();
        line.push('\n');
        self.stdin
            .write_all(line.as_bytes())
            .expect("the gateway is still reading");
        self.stdin.flush().expect("flush");
    }

    fn diagnostic_tail(&self) -> String {
        let mut text = String::new();
        while let Ok(line) = self.diagnostics.try_recv() {
            text.push_str(&line);
            text.push('\n');
        }
        text
    }

    /// Reads until the response whose `id` matches, collecting everything else as notifications.
    fn await_response(&mut self, id: u64) -> Value {
        loop {
            let line = match self.lines.recv_timeout(Duration::from_secs(60)) {
                Ok(line) => line,
                Err(error) => panic!(
                    "no reply for id {id} ({error}); gateway said:\n{}",
                    self.diagnostic_tail()
                ),
            };
            let message: Value = serde_json::from_str(&line).expect("the gateway speaks JSON");
            if message.get("id") == Some(&json!(id)) && message.get("method").is_none() {
                return message;
            }
            self.seen.push(message);
        }
    }

    /// Waits for a `method` request from the gateway (a permission card) and returns it.
    fn await_gateway_request(&mut self, method: &str) -> Value {
        loop {
            let line = match self.lines.recv_timeout(Duration::from_secs(60)) {
                Ok(line) => line,
                Err(error) => panic!(
                    "no {method} from the gateway ({error}); it said:\n{}",
                    self.diagnostic_tail()
                ),
            };
            let message: Value = serde_json::from_str(&line).expect("the gateway speaks JSON");
            if message.get("method").and_then(Value::as_str) == Some(method) {
                return message;
            }
            self.seen.push(message);
        }
    }

    fn request(&mut self, method: &str, params: Value) -> Value {
        let id = self.next_id;
        self.next_id += 1;
        self.send(json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}));
        self.await_response(id)
    }

    fn start_prompt(&mut self, params: Value) -> u64 {
        let id = self.next_id;
        self.next_id += 1;
        self.send(json!({"jsonrpc":"2.0","id":id,"method":"session/prompt","params":params}));
        id
    }

    /// The next frame of any kind, kept for the assertions that read the stream themselves.
    fn recv(&mut self) -> Value {
        let line = match self.lines.recv_timeout(Duration::from_secs(60)) {
            Ok(line) => line,
            Err(error) => panic!(
                "no frame from the gateway ({error}); it said:\n{}",
                self.diagnostic_tail()
            ),
        };
        let message: Value = serde_json::from_str(&line).expect("the gateway speaks JSON");
        self.seen.push(message.clone());
        message
    }

    fn notify(&mut self, method: &str, params: Value) {
        self.send(json!({"jsonrpc": "2.0", "method": method, "params": params}));
    }

    fn updates<'a>(&'a self, session: &'a str, kind: &'a str) -> Vec<Value> {
        self.seen
            .iter()
            .filter(|message| {
                message.get("method").and_then(Value::as_str) == Some("session/update")
                    && message["params"]["sessionId"] == json!(session)
                    && message["params"]["update"]["sessionUpdate"] == json!(kind)
            })
            .cloned()
            .collect()
    }

    fn text_of(updates: &[Value]) -> String {
        updates
            .iter()
            .filter_map(|update| update["params"]["update"]["content"]["text"].as_str())
            .collect::<String>()
    }
}

impl Drop for Client {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn handshake(client: &mut Client) -> String {
    let init = client.request(
        "initialize",
        json!({
            "protocolVersion": 1,
            "clientCapabilities": {"fs": {"readTextFile": false, "writeTextFile": false},
                                   "terminal": false},
        }),
    );
    assert_eq!(init["result"]["protocolVersion"], json!(1));
    assert_eq!(
        init["result"]["agentCapabilities"]["promptCapabilities"]["image"],
        json!(true),
        "the gateway carries pictures, so it says so; whether a model can *see* one is a \
         separate fact the turn reports per image (§16.7 X1)"
    );
    assert_eq!(
        init["result"]["agentCapabilities"]["promptCapabilities"]["audio"],
        json!(false),
        "the gateway must not claim a capability it refuses below"
    );
    let session = client.request("session/new", json!({"cwd": ".", "mcpServers": []}));
    session["result"]["sessionId"]
        .as_str()
        .expect("a session id")
        .to_string()
}

#[test]
fn a_complete_task_chain_survives_a_reconnect_without_replaying_side_effects() {
    let root = temp_dir("chain");
    let script = write_script(
        &root,
        vec![
            ScriptedTurn::text("first answer"),
            ScriptedTurn::text("second answer"),
        ],
    );
    let mut client = Client::spawn(&root, &script, "allow");
    let session = handshake(&mut client);

    let first = client.request(
        "session/prompt",
        json!({
            "sessionId": session,
            "prompt": [{"type": "text", "text": "say something"}],
            "_meta": {"submissionId": "acp-chain-1"},
        }),
    );
    assert_eq!(
        first["result"]["stopReason"],
        json!("end_turn"),
        "the turn finished: {first}"
    );
    assert_eq!(
        first["result"]["_meta"]["submissionId"],
        json!("acp-chain-1")
    );
    let chunks = client.updates(&session, "agent_message_chunk");
    assert!(
        Client::text_of(&chunks).contains("first answer"),
        "the model's words must arrive as session/update chunks, got {chunks:?}"
    );

    // The reconnect: same submission id. Answered from the record, with no second model call —
    // which the next prompt proves, because it still gets the *second* scripted turn.
    let replay = client.request(
        "session/prompt",
        json!({
            "sessionId": session,
            "prompt": [{"type": "text", "text": "say something"}],
            "_meta": {"submissionId": "acp-chain-1"},
        }),
    );
    assert_eq!(
        replay["result"]["_meta"]["replayed"],
        json!(true),
        "{replay}"
    );
    assert_eq!(
        replay["result"]["stopReason"],
        json!("end_turn"),
        "the recorded answer is the answer"
    );

    let second = client.request(
        "session/prompt",
        json!({
            "sessionId": session,
            "prompt": [{"type": "text", "text": "again"}],
            "_meta": {"submissionId": "acp-chain-2"},
        }),
    );
    assert_eq!(second["result"]["stopReason"], json!("end_turn"));
    let all = Client::text_of(&client.updates(&session, "agent_message_chunk"));
    assert!(
        all.contains("second answer"),
        "the replay must not have consumed a scripted turn; text so far: {all}"
    );
    assert_eq!(
        all.matches("first answer").count(),
        1,
        "the replayed prompt must not have re-run the model"
    );
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn unsupported_content_and_methods_are_refused_in_the_open() {
    let root = temp_dir("unsupported");
    let script = write_script(&root, vec![ScriptedTurn::text("unused")]);
    let mut client = Client::spawn(&root, &script, "allow");
    let session = handshake(&mut client);

    let image = client.request(
        "session/prompt",
        json!({
            "sessionId": session,
            "prompt": [{"type": "image", "mimeType": "image/png", "data": "AAAA"}],
        }),
    );
    assert_eq!(
        image["error"]["data"]["unsupported"],
        json!("image.not_an_image"),
        "an image block is a type this gateway now carries, so the refusal is about the bytes \
         rather than the type — and it still names what was wrong: {image}"
    );

    let audio = client.request(
        "session/prompt",
        json!({
            "sessionId": session,
            "prompt": [{"type": "audio", "mimeType": "audio/wav", "data": "AAAA"}],
        }),
    );
    assert_eq!(
        audio["error"]["data"]["unsupported"],
        json!("content.audio"),
        "a type this gateway does not carry is still refused as a type: {audio}"
    );

    let fs = client.request(
        "fs/read_text_file",
        json!({"sessionId": session, "path": "x"}),
    );
    assert_eq!(
        fs["error"]["data"]["unsupported"],
        json!("fs/read_text_file"),
        "{fs}"
    );
    assert_eq!(fs["error"]["code"], json!(-32601));

    let unknown = client.request("session/load", json!({"sessionId": "session:nope"}));
    assert_eq!(
        unknown["error"]["data"]["unsupported"],
        json!("session.load"),
        "{unknown}"
    );

    // The recorded refusals did not consume the scripted model: a real prompt still works.
    let prompt = client.request(
        "session/prompt",
        json!({"sessionId": session, "prompt": [{"type": "text", "text": "hi"}]}),
    );
    assert_eq!(
        prompt["result"]["stopReason"],
        json!("end_turn"),
        "{prompt}"
    );
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn cancel_stops_the_running_turn() {
    let root = temp_dir("cancel-approval");
    let mut slow = ScriptedTurn::text("slow answer");
    slow.delay_ms = Some(1_500);
    let target = root.join("workspace").join("approved.txt");
    let script = write_script(
        &root,
        vec![
            slow,
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".into(),
                arguments: json!({
                    "path": pet_kernel::paths::display_path(&target),
                    "content": "written after the approval\n",
                }),
                delay_ms: None,
            }]),
            ScriptedTurn::text("wrote it"),
        ],
    );
    let mut client = Client::spawn(&root, &script, "ask");
    let session = handshake(&mut client);

    // Cancel: the turn is running when the notification arrives.
    let id = client.next_id;
    client.next_id += 1;
    client.send(json!({
        "jsonrpc": "2.0", "id": id, "method": "session/prompt",
        "params": {"sessionId": session, "prompt": [{"type": "text", "text": "take your time"}],
                   "_meta": {"submissionId": "acp-cancel-1"}},
    }));
    std::thread::sleep(Duration::from_millis(300));
    client.notify("session/cancel", json!({"sessionId": session}));
    let cancelled = client.await_response(id);
    assert_eq!(
        cancelled["result"]["stopReason"],
        json!("cancelled"),
        "cancel is the client's own words, and the turn must stop: {cancelled}"
    );
    assert!(
        client
            .seen
            .iter()
            .all(|frame| frame.get("method").is_some()),
        "the cancel notification must not receive a JSON-RPC response: {:?}",
        client.seen
    );
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn an_approval_travels_as_a_permission_request_and_a_refusal_writes_nothing() {
    let root = temp_dir("approval");
    let target = root.join("workspace").join("approved.txt");
    let script = write_script(
        &root,
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".into(),
                arguments: json!({
                    "path": pet_kernel::paths::display_path(&target),
                    "content": "written after the approval
                ",
                }),
                delay_ms: None,
            }]),
            ScriptedTurn::text("wrote it"),
        ],
    );
    let mut client = Client::spawn(&root, &script, "ask");
    let session = handshake(&mut client);

    let id = client.next_id;
    client.next_id += 1;
    client.send(json!({
        "jsonrpc": "2.0", "id": id, "method": "session/prompt",
        "params": {"sessionId": session, "prompt": [{"type": "text", "text": "write the file"}],
                   "_meta": {"submissionId": "acp-approval-1"}},
    }));
    let card = client.await_gateway_request("session/request_permission");
    assert_eq!(card["params"]["sessionId"], json!(session));
    let options = card["params"]["options"].as_array().expect("options");
    assert!(options
        .iter()
        .any(|option| option["optionId"] == json!("allow")));
    // Refuse it: nothing may be written.
    client.send(json!({
        "jsonrpc": "2.0",
        "id": card["id"].clone(),
        "result": {"outcome": {"outcome": "selected", "optionId": "reject"}},
    }));
    let refused = client.await_response(id);
    assert_eq!(
        refused["result"]["stopReason"],
        json!("end_turn"),
        "the turn still finishes: {refused}"
    );
    assert!(
        !target.exists(),
        "a refused approval must leave no side effect on disk"
    );
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn every_message_chunk_names_the_message_it_belongs_to() {
    let root = temp_dir("message-id");
    let script = write_script(
        &root,
        vec![
            ScriptedTurn::text("the first answer"),
            ScriptedTurn::text("the second answer"),
        ],
    );
    let mut client = Client::spawn(&root, &script, "allow");
    let session = handshake(&mut client);

    for (index, text) in [(1, "ask once"), (2, "ask twice")] {
        let answer = client.request(
            "session/prompt",
            json!({
                "sessionId": session,
                "prompt": [{"type": "text", "text": text}],
                "_meta": {"submissionId": format!("acp-msg-{index}")},
            }),
        );
        assert_eq!(
            answer["result"]["stopReason"],
            json!("end_turn"),
            "{answer}"
        );
    }

    let id_of = |update: &Value| {
        update["params"]["update"]["messageId"]
            .as_str()
            .map(str::to_string)
            .unwrap_or_else(|| {
                panic!(
                    "every message chunk names its message (ACP's ContentChunk.messageId): {update}"
                )
            })
    };
    let chunks = client.updates(&session, "agent_message_chunk");
    assert!(
        chunks.len() >= 4,
        "two answers of several chunks each, got {chunks:?}"
    );
    let mut ids: Vec<String> = Vec::new();
    for chunk in &chunks {
        ids.push(id_of(chunk));
    }
    assert!(
        ids.windows(2).any(|pair| pair[0] != pair[1]),
        "two answers cannot share one message id: {ids:?}"
    );
    // Contiguous runs: a chunk of one message never appears after a chunk of the next one, so
    // the id sequence is exactly the answer boundaries, not an id per chunk.
    let mut runs: Vec<&String> = Vec::new();
    for id in &ids {
        if runs.last() != Some(&id) {
            runs.push(id);
        }
    }
    assert_eq!(
        runs.len(),
        2,
        "one run of chunks per answer, and each run one message: {ids:?}"
    );

    // The same identity survives a reconnect: `session/load` replays the conversation from the
    // log, and a replayed record names the same message it named live — twice in a row, since
    // reading history must not invent new ids. The first gateway has to be gone first: it holds
    // the store's lease while it lives.
    drop(client);
    let mut reconnecting = Client::spawn(&root, &script, "allow");
    handshake(&mut reconnecting);
    let loaded = reconnecting.request(
        "session/load",
        json!({"sessionId": session, "cwd": ".", "mcpServers": []}),
    );
    assert!(
        loaded.get("result").is_some(),
        "history is read back: {loaded}"
    );
    let replayed = reconnecting.updates(&session, "agent_message_chunk");
    assert_eq!(
        replayed.len(),
        2,
        "one frame per durable message: {replayed:?}"
    );
    let first_load: Vec<String> = replayed.iter().map(id_of).collect();
    assert_ne!(first_load[0], first_load[1], "{first_load:?}");
    let second = reconnecting.request(
        "session/load",
        json!({"sessionId": session, "cwd": ".", "mcpServers": []}),
    );
    assert!(second.get("result").is_some(), "{second}");
    let replayed_again = reconnecting.updates(&session, "agent_message_chunk");
    let second_load: Vec<String> = replayed_again[replayed.len()..].iter().map(id_of).collect();
    assert_eq!(
        first_load, second_load,
        "the same record replays under the same message id"
    );
    let users = reconnecting.updates(&session, "user_message_chunk");
    assert_eq!(users.len(), 4, "one frame per prompt per load: {users:?}");
    let user_ids: Vec<String> = users.iter().map(id_of).collect();
    assert_eq!(
        user_ids[..2],
        user_ids[2..],
        "each prompt keeps its own message id across two reads of the same log: {user_ids:?}"
    );
    assert_ne!(user_ids[0], user_ids[1], "{user_ids:?}");
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn idle_cancel_request_cannot_ack_a_stop() {
    let root = temp_dir("idle-cancel");
    let script = write_script(&root, vec![ScriptedTurn::text("still fresh")]);
    let mut client = Client::spawn(&root, &script, "allow");
    let session = handshake(&mut client);
    client.notify("session/cancel", json!({"sessionId": session}));
    let cancel = client.request("session/cancel", json!({"sessionId": session}));
    assert!(cancel.get("error").is_some(), "{cancel}");
    let prompt = client.request(
        "session/prompt",
        json!({
            "sessionId": session,
            "prompt": [{"type":"text", "text":"continue"}],
        }),
    );
    assert_eq!(prompt["result"]["stopReason"], "end_turn", "{prompt}");
}

// ---------------------------------------------------------------------------
// One Stop is one prompt's fact, at every moment of that prompt's life
// ---------------------------------------------------------------------------

/// The gateway's store, read-only, so the test can read the records the process wrote without
/// sharing a single Rust type with it.
fn store_reader(root: &Path) -> rusqlite::Connection {
    let connection = rusqlite::Connection::open_with_flags(
        pet_store::schema::db_path(root),
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
    )
    .expect("the gateway's store is readable while the gateway holds it");
    connection
        .execute_batch("PRAGMA busy_timeout = 5000;")
        .expect("busy timeout");
    connection
}

/// A writer for fixture triggers, held by the test rather than by the gateway.
fn store_fixture(root: &Path) -> rusqlite::Connection {
    let connection = rusqlite::Connection::open(pet_store::schema::db_path(root))
        .expect("the gateway's store opens for the fixture");
    connection
        .execute_batch("PRAGMA busy_timeout = 5000;")
        .expect("busy timeout");
    connection
}

/// One event of one turn: its id, the whole envelope, and whether it was published.
fn events_of(
    connection: &rusqlite::Connection,
    category: &str,
    turn: &str,
) -> Vec<(String, Value, Option<String>)> {
    let mut statement = connection
        .prepare(
            "SELECT event_id, envelope, published_at FROM events \
             WHERE category = ?1 AND turn_id = ?2 ORDER BY sequence",
        )
        .expect("the log is queryable");
    let rows = statement
        .query_map(rusqlite::params![category, turn], |row| {
            Ok((
                row.get::<_, String>(0)?,
                row.get::<_, String>(1)?,
                row.get::<_, Option<String>>(2)?,
            ))
        })
        .expect("the query runs")
        .collect::<Result<Vec<_>, _>>()
        .expect("rows decode");
    rows.into_iter()
        .map(|(id, envelope, published)| {
            let envelope: Value = serde_json::from_str(&envelope).expect("the envelope is JSON");
            (id, envelope, published)
        })
        .collect()
}

fn wait_for<T>(limit: Duration, mut probe: impl FnMut() -> Option<T>) -> T {
    let started = std::time::Instant::now();
    loop {
        if let Some(found) = probe() {
            return found;
        }
        assert!(
            started.elapsed() < limit,
            "the record this test waits for never appeared within {limit:?}"
        );
        std::thread::sleep(Duration::from_millis(20));
    }
}

/// File rendezvous for the actual stdio subprocess. The runner names its turn when
/// it reaches the requested boundary, then waits for the client to release it.
struct StopGate {
    dir: PathBuf,
}

impl StopGate {
    fn arm(root: &Path, stage: &str, session_id: &str) -> Self {
        let dir = root
            .join("stop-boundaries")
            .join(stage)
            .join(session_id.replace(':', "-"));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        Self { dir }
    }

    fn turn(&self) -> String {
        wait_for(Duration::from_secs(15), || {
            self.dir
                .join("ready")
                .exists()
                .then(|| std::fs::read_to_string(self.dir.join("turn")).unwrap())
        })
    }
}

impl Drop for StopGate {
    fn drop(&mut self) {
        let _ = std::fs::write(self.dir.join("release"), []);
    }
}

#[test]
fn a_stop_is_one_prompts_fact_at_each_moment_of_that_prompt() {
    let root = temp_dir("stop-moments");
    let script = write_script(
        &root,
        vec![
            ScriptedTurn::text("the idle prompt's answer"),
            ScriptedTurn::text("the successor answer"),
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "task.spawn".into(),
                arguments: json!({
                    "task": "hold this child open until it is stopped",
                    "workspaceMode": "read_only",
                    "budget": {"modelRequests": 2},
                }),
                delay_ms: None,
            }]),
            {
                let mut slow = ScriptedTurn::text("the parent was asked a second time");
                slow.delay_ms = Some(60_000);
                slow
            },
            {
                let mut slow = ScriptedTurn::text("the child's answer");
                slow.delay_ms = Some(60_000);
                slow
            },
        ],
    );
    let mut client = Client::spawn(&root, &script, "allow");
    let session = handshake(&mut client);

    // ---- 1. idle: the statement names nothing that is running -------------------------
    client.notify("session/cancel", json!({"sessionId": session}));
    let refused = client.request("session/cancel", json!({"sessionId": session}));
    assert_eq!(
        refused["error"]["code"],
        json!(-32600),
        "an id-bearing cancel is not a notification and is refused as one: {refused}"
    );
    assert_eq!(
        refused["error"]["data"]["unsupported"],
        json!("session.cancel"),
        "the refusal keeps the field a client already reads: {refused}"
    );
    assert_eq!(refused["error"]["data"]["sessionId"], json!(session));

    let first = client.request(
        "session/prompt",
        json!({
            "sessionId": session,
            "prompt": [{"type": "text", "text": "say something"}],
            "_meta": {"submissionId": "acp-stop-idle-1"},
        }),
    );
    assert_eq!(
        first["result"]["stopReason"],
        json!("end_turn"),
        "a cancel on an idle session belongs to no prompt, so the next prompt runs: {first}"
    );
    assert_eq!(first["result"]["_meta"]["modelCalls"], json!(1), "{first}");

    let fixture = store_fixture(&root);
    let gate = StopGate::arm(&root, "preinstall", &session);
    let id = client.start_prompt(json!({
        "sessionId": session,
        "prompt": [{"type":"text","text":"stop before install"}],
        "_meta": {"submissionId":"acp-preinstall-1"},
    }));
    let preinstall_turn = gate.turn();
    let rows: u32 = fixture
        .query_row(
            "SELECT count(*) FROM turns WHERE turn_id = ?1",
            [&preinstall_turn],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(rows, 0);
    let before = pet_kernel::time::now_rfc3339_millis();
    client.notify("session/cancel", json!({"sessionId":session}));
    let during_prompt = client.request("session/cancel", json!({"sessionId":session}));
    assert_eq!(
        during_prompt["error"]["data"]["unsupported"],
        "session.cancel"
    );
    let after = pet_kernel::time::now_rfc3339_millis();
    drop(gate);
    let stopped = client.await_response(id);
    assert_eq!(stopped["result"]["_meta"]["turnId"], preinstall_turn);

    assert_eq!(
        stopped["result"]["stopReason"],
        json!("cancelled"),
        "the prompt the cancel named is the one that stopped: {stopped}"
    );
    assert_eq!(
        stopped["result"]["_meta"]["modelCalls"],
        json!(0),
        "a cancel read before the claim exists stops the turn before its first request: {stopped}"
    );

    let reader = store_reader(&root);
    let terminals = events_of(&reader, "turn_terminal", &preinstall_turn);
    assert_eq!(
        terminals.len(),
        1,
        "one prompt, one terminal: {terminals:?}"
    );
    let terminal = &terminals[0].1;
    assert_eq!(
        terminal["payload"]["terminalState"], "cancelled",
        "{terminal}"
    );
    assert_eq!(
        terminal["payload"]["reasonCodes"][0]["code"], "user_cancelled",
        "the ACP reason is the turn's own first cause: {terminal}"
    );
    assert_eq!(
        terminal["payload"]["finalizationAttempts"], 0,
        "a cancelled branch never finalizes with a model: {terminal}"
    );
    assert_eq!(
        events_of(&reader, "model_message", &preinstall_turn).len(),
        0,
        "no model request was made for this prompt"
    );
    let turn_row: Option<String> = fixture
        .query_row(
            "SELECT started_at FROM turns WHERE turn_id = ?1",
            rusqlite::params![preinstall_turn],
            |row| row.get(0),
        )
        .ok();
    assert!(
        turn_row.is_some(),
        "the turn really started (its row exists) and the stop still won before the model"
    );
    let resolutions = events_of(&reader, "cancel_resolution", &preinstall_turn);
    assert_eq!(resolutions.len(), 1, "{resolutions:?}");
    let resolution = &resolutions[0].1;
    assert_eq!(
        resolution["payload"]["cancelReason"], "user_stop",
        "{resolution}"
    );
    let requested_at = resolution["payload"]["requestedAt"]
        .as_str()
        .expect("the resolution states when the stop was requested");
    assert!(
        before.as_str() <= requested_at && requested_at <= after.as_str(),
        "the durable resolution carries the notification's own time ({requested_at}), not a \
         later time the turn chose: window [{before}, {after}]"
    );
    assert_eq!(
        resolution["payload"]["modelCallsAfterCancel"], 0,
        "{resolution}"
    );

    let gate = StopGate::arm(&root, "sealed", &session);
    let id = client.start_prompt(json!({
        "sessionId": session,
        "prompt": [{"type":"text","text":"are you still there?"}],
        "_meta": {"submissionId":"acp-stop-successor-1"},
    }));
    let sealed_turn = gate.turn();
    assert!(events_of(&reader, "turn_terminal", &sealed_turn).is_empty());
    client.notify("session/cancel", json!({"sessionId":session}));
    let late = client.request("session/cancel", json!({"sessionId":session}));
    assert_eq!(late["error"]["data"]["unsupported"], "session.cancel");
    assert!(events_of(&reader, "turn_terminal", &sealed_turn).is_empty());
    drop(gate);
    let successor = client.await_response(id);
    assert_eq!(successor["result"]["_meta"]["turnId"], sealed_turn);
    assert_eq!(events_of(&reader, "turn_terminal", &sealed_turn).len(), 1);

    assert_eq!(
        successor["result"]["stopReason"],
        json!("end_turn"),
        "the late statement did not reach the next prompt's token: {successor}"
    );
    let successor_turn = successor["result"]["_meta"]["turnId"].as_str().unwrap();
    assert_eq!(
        successor["result"]["_meta"]["modelCalls"],
        json!(1),
        "{successor}"
    );
    assert_eq!(
        events_of(&reader, "cancel_resolution", successor_turn).len(),
        0,
        "the successor was never cancelled"
    );
    let answered = Client::text_of(&client.updates(&session, "agent_message_chunk"));
    assert!(
        answered.contains("the successor answer"),
        "the successor got its own scripted turn: {answered:?}"
    );

    // ---- 4. a real child, cascaded by the same stop -----------------------------------
    let id = client.start_prompt(json!({
        "sessionId": session,
        "prompt": [{"type": "text", "text": "delegate this and wait"}],
        "_meta": {"submissionId": "acp-child-1"},
    }));
    // The spawn's own result is on the wire before the child is in flight: waiting for it is
    // what makes "the child exists when the parent is stopped" a fact, not a race.
    loop {
        let frame = client.recv();
        let update = &frame["params"]["update"];
        if update["sessionUpdate"] == json!("tool_call_update")
            && frame["params"]["sessionId"] == session
            && update["status"] == json!("completed")
        {
            break;
        }
    }
    let child_before = pet_kernel::time::now_rfc3339_millis();
    client.notify("session/cancel", json!({"sessionId": session}));
    let stopped_parent = client.await_response(id);
    let child_after = pet_kernel::time::now_rfc3339_millis();
    assert_eq!(
        stopped_parent["result"]["stopReason"],
        json!("cancelled"),
        "{stopped_parent}"
    );

    let child_turn = stopped_parent["result"]["_meta"]["turnId"]
        .as_str()
        .unwrap();
    let parent_resolution = events_of(&reader, "cancel_resolution", child_turn);
    assert_eq!(parent_resolution.len(), 1, "{parent_resolution:?}");
    assert_eq!(
        parent_resolution[0].1["payload"]["cancelReason"], "user_stop",
        "the parent's first cause is ACP's own reason, not a cascade's: {:?}",
        parent_resolution[0].1
    );
    let parent_requested_at = parent_resolution[0].1["payload"]["requestedAt"]
        .as_str()
        .expect("a request time");
    assert!(
        child_before.as_str() <= parent_requested_at && parent_requested_at <= child_after.as_str(),
        "the parent's stop keeps the time ACP stated ({parent_requested_at}), window \
         [{child_before}, {child_after}]"
    );
    let child_rows = wait_for(Duration::from_secs(20), || {
        let mut statement = fixture
            .prepare("SELECT state FROM task_children WHERE parent_turn_id = ?1")
            .expect("the task table is queryable");
        let states = statement
            .query_map(rusqlite::params![child_turn], |row| row.get::<_, String>(0))
            .expect("the query runs")
            .collect::<Result<Vec<_>, _>>()
            .expect("rows decode");
        (!states.is_empty()).then_some(states)
    });
    assert_eq!(
        child_rows,
        vec!["settled".to_string()],
        "the spawned child settled with the parent's stop"
    );
    let child_result = wait_for(Duration::from_secs(20), || {
        let mut statement = fixture
            .prepare("SELECT kind FROM task_results WHERE parent_turn_id = ?1")
            .expect("the result table is queryable");
        let kinds = statement
            .query_map(rusqlite::params![child_turn], |row| row.get::<_, String>(0))
            .expect("the query runs")
            .collect::<Result<Vec<_>, _>>()
            .expect("rows decode");
        (!kinds.is_empty()).then_some(kinds)
    });
    assert_eq!(
        child_result,
        vec!["cancelled".to_string()],
        "a real child is cancelled by the turn's stop, not left running"
    );

    // Every notification the client sent was answered by nothing: the frames it saw are all
    // notifications from the gateway, never a JSON-RPC response to a cancel.
    assert!(
        client
            .seen
            .iter()
            .all(|frame| frame.get("method").is_some()),
        "a cancel notification must not receive a JSON-RPC response: {:?}",
        client
            .seen
            .iter()
            .filter(|frame| frame.get("method").is_none())
            .collect::<Vec<_>>()
    );

    // The idle prompt's own record: one terminal — the fifth state, since the submission
    // declared no criterion — and no cancel resolution that could be read as its own stop.
    let idle_turn = first["result"]["_meta"]["turnId"].as_str().unwrap();
    let idle_terminals = events_of(&reader, "turn_terminal", idle_turn);
    assert_eq!(idle_terminals.len(), 1);
    assert_eq!(
        idle_terminals[0].1["payload"]["terminalState"], "delivered_unverified",
        "a prompt that declared no criterion delivered without one: {:?}",
        idle_terminals[0].1
    );
    assert_eq!(
        events_of(&reader, "cancel_resolution", idle_turn).len(),
        0,
        "the idle notification was not a statement about this prompt"
    );

    drop(reader);
    drop(fixture);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn identical_submission_names_are_isolated_across_acp_sessions() {
    let root = temp_dir("same-submission");
    let script = write_script(
        &root,
        vec![ScriptedTurn::text("first"), ScriptedTurn::text("second")],
    );
    let mut client = Client::spawn(&root, &script, "allow");
    let first = handshake(&mut client);
    let second = client.request("session/new", json!({"cwd":".","mcpServers":[]}));
    let second = second["result"]["sessionId"].as_str().unwrap();
    let prompt = |session: &str| {
        json!({
            "sessionId": session,
            "prompt": [{"type":"text","text":"answer"}],
            "_meta": {"submissionId":"same-name"},
        })
    };
    let a = client.request("session/prompt", prompt(&first));
    assert_eq!(a["result"]["stopReason"], "end_turn", "{a}");

    let gate = StopGate::arm(&root, "preinstall", second);
    let b_id = client.start_prompt(prompt(second));
    let b_turn_before_install = gate.turn();
    let db = store_fixture(&root);
    let b_rows: u32 = db
        .query_row(
            "SELECT count(*) FROM turns WHERE turn_id = ?1 AND session_id = ?2",
            rusqlite::params![b_turn_before_install, second],
            |row| row.get(0),
        )
        .unwrap();
    assert_eq!(b_rows, 0);
    client.notify("session/cancel", json!({"sessionId": second}));
    // The gateway answers frames in order, so this reply proves the notification above was
    // processed while the turn was still blocked before installation.
    let during = client.request("session/cancel", json!({"sessionId": second}));
    assert_eq!(
        during["error"]["data"]["unsupported"], "session.cancel",
        "{during}"
    );
    drop(gate);
    let b = client.await_response(b_id);
    assert_eq!(b["result"]["stopReason"], "cancelled", "{b}");
    assert_eq!(b["result"]["_meta"]["modelCalls"], 0, "{b}");
    assert_eq!(b["result"]["_meta"]["turnId"], b_turn_before_install);
    let a_turn = a["result"]["_meta"]["turnId"].as_str().unwrap();
    let b_turn = b["result"]["_meta"]["turnId"].as_str().unwrap();
    assert_ne!(a_turn, b_turn);
    for (turn, expected_session) in [(a_turn, first.as_str()), (b_turn, second)] {
        let owner: String = db
            .query_row(
                "SELECT session_id FROM turns WHERE turn_id = ?1",
                [turn],
                |row| row.get(0),
            )
            .unwrap();
        assert_eq!(owner, expected_session);
    }
    assert_eq!(events_of(&db, "cancel_resolution", a_turn).len(), 0);
    assert_eq!(events_of(&db, "cancel_resolution", b_turn).len(), 1);
    drop(db);
    drop(client);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn a_refused_terminal_append_replays_the_recovered_stop_on_both_connections() {
    let root = temp_dir("recovered-refusal");
    let mut slow = ScriptedTurn::text("should be stopped");
    slow.delay_ms = Some(60_000);
    let script = write_script(
        &root,
        vec![
            ScriptedTurn::text("first round"),
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".into(),
                arguments: json!({"path":root.join("workspace/changed.txt"),"content":"once"}),
                delay_ms: None,
            }]),
            slow,
        ],
    );
    let mut client = Client::spawn(&root, &script, "allow");
    let session = handshake(&mut client);
    let warmup = client.request(
        "session/prompt",
        json!({"sessionId":session,"prompt":[{"type":"text","text":"warmup"}]}),
    );
    assert_eq!(warmup["result"]["stopReason"], "end_turn");
    let db = store_fixture(&root);
    db.execute_batch("CREATE TRIGGER refusal_fixture BEFORE INSERT ON events WHEN NEW.category = 'turn_terminal' BEGIN SELECT RAISE(ABORT, 'fixture ACP append'); END;").unwrap();
    let params = json!({"sessionId":session,"prompt":[{"type":"text","text":"write then wait"}],"_meta":{"submissionId":"recover-me"}});
    let id = client.next_id;
    client.next_id += 1;
    client.send(json!({"jsonrpc":"2.0","id":id,"method":"session/prompt","params":params}));
    loop {
        let frame = client.recv();
        let update = &frame["params"]["update"];
        if update["sessionUpdate"] == "tool_call_update" && update["status"] == "completed" {
            break;
        }
    }
    client.notify("session/cancel", json!({"sessionId":session}));
    let refusal = client.await_response(id);
    assert_eq!(refusal["result"]["stopReason"], "refusal", "{refusal}");
    let error = &refusal["result"]["_meta"]["error"];
    assert!(
        error.as_str().unwrap().contains("fixture ACP append"),
        "{refusal}"
    );
    let turn = refusal["result"]["_meta"]["turnId"].as_str().unwrap();
    db.execute_batch("DROP TRIGGER refusal_fixture;").unwrap();
    wait_for(Duration::from_secs(10), || {
        events_of(&db, "turn_terminal", turn)
            .into_iter()
            .find(|row| row.2.is_some())
    });
    let same_process = client.request("session/prompt", params.clone());
    drop(client);
    let empty_script = write_script(&root, vec![]);
    let mut reopened = Client::spawn(&root, &empty_script, "allow");
    handshake(&mut reopened);
    let loaded = reopened.request(
        "session/load",
        json!({"sessionId":session,"cwd":".","mcpServers":[]}),
    );
    assert!(loaded.get("result").is_some(), "{loaded}");
    let after_restart = reopened.request("session/prompt", params);
    for reply in [same_process, after_restart] {
        assert_eq!(reply["result"]["stopReason"], "cancelled", "{reply}");
        assert_eq!(reply["result"]["_meta"]["replayed"], true, "{reply}");
        assert_eq!(reply["result"]["_meta"]["error"], *error, "{reply}");
    }
    assert_eq!(events_of(&db, "turn_terminal", turn).len(), 1);
    assert_eq!(events_of(&db, "cancel_resolution", turn).len(), 1);
    assert_eq!(events_of(&db, "tool_result", turn).len(), 1);
    drop(db);
    drop(reopened);
    let _ = std::fs::remove_dir_all(root);
}
