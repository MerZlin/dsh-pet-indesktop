//! W33-N09: the two things a thin ACP gateway owed its client and did not send.
//!
//! Both are *projections of the one event log*, not a second source of truth:
//!
//! 1. **History is readable.** `session/load` answers after streaming the session's own
//!    durable records back as `user_message_chunk` / `agent_message_chunk`, and the reply
//!    states how many it sent. The load that matters is the one after a restart — the
//!    process that wrote the history is gone — so the first test prompts in one process and
//!    loads in another.
//! 2. **A tool call has a life.** Before this, the only tool frame a client ever saw was
//!    the permission card: an auto-approved call, a denied call and a failed call all left
//!    nothing on the wire. A call now starts (`tool_call`, pending), runs
//!    (`tool_call_update`, in_progress) and ends (`tool_call_update`, completed or failed
//!    with what the tool said).
//!
//! The client here speaks the wire only — newline-delimited JSON-RPC in, out — so nothing
//! in this test shares a Rust type with the gateway. Every frame asserted below was read
//! from the process's stdout.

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
        "pet-harness-acp-history-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(dir.join("workspace")).expect("temp dir");
    dir
}

fn write_script(root: &Path, turns: Vec<ScriptedTurn>) -> PathBuf {
    let path = root.join("script.json");
    std::fs::write(&path, Script::new(turns).to_json()).expect("script file");
    path
}

struct Client {
    child: Child,
    stdin: ChildStdin,
    lines: Receiver<String>,
    /// Every frame that was not the reply being awaited, in arrival order.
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
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::from(
                std::fs::File::create(root.join("gateway.err")).expect("stderr file"),
            ))
            .spawn()
            .expect("the gateway starts");
        let stdin = child.stdin.take().expect("stdin");
        let stdout = child.stdout.take().expect("stdout");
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
        Client {
            child,
            stdin,
            lines,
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

    fn await_response(&mut self, id: u64) -> Value {
        loop {
            let line = match self.lines.recv_timeout(Duration::from_secs(60)) {
                Ok(line) => line,
                Err(error) => panic!("no reply for id {id} ({error})"),
            };
            let message: Value = serde_json::from_str(&line).expect("the gateway speaks JSON");
            if message.get("id") == Some(&json!(id)) && message.get("method").is_none() {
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

    fn handshake(&mut self) -> String {
        let init = self.request(
            "initialize",
            json!({
                "protocolVersion": 1,
                "clientCapabilities": {"fs": {"readTextFile": false, "writeTextFile": false},
                                       "terminal": false},
            }),
        );
        assert_eq!(init["result"]["protocolVersion"], json!(1));
        assert_eq!(
            init["result"]["agentCapabilities"]["loadSession"],
            json!(true),
            "the gateway must advertise the capability it now honours: {init}"
        );
        let session = self.request("session/new", json!({"cwd": ".", "mcpServers": []}));
        session["result"]["sessionId"]
            .as_str()
            .expect("a session id")
            .to_string()
    }

    /// Every `session/update` this client received for one session, in arrival order.
    fn frames(&self, session: &str) -> Vec<Value> {
        self.seen
            .iter()
            .filter(|message| {
                message.get("method").and_then(Value::as_str) == Some("session/update")
                    && message["params"]["sessionId"] == json!(session)
            })
            .map(|message| message["params"]["update"].clone())
            .collect()
    }

    fn frames_of(frames: &[Value], kind: &str) -> Vec<Value> {
        frames
            .iter()
            .filter(|update| update["sessionUpdate"] == json!(kind))
            .cloned()
            .collect()
    }

    /// The text a set of updates carries, for both shapes ACP uses: a message chunk holds
    /// `content` as one block, a tool frame holds `content` as a list of them.
    fn text_of(updates: &[Value]) -> String {
        let mut text = String::new();
        for update in updates {
            match &update["content"] {
                Value::Object(block) => {
                    if let Some(chunk) = block.get("text").and_then(Value::as_str) {
                        text.push_str(chunk);
                    }
                }
                Value::Array(blocks) => {
                    for block in blocks {
                        if let Some(chunk) = block.pointer("/content/text").and_then(Value::as_str)
                        {
                            text.push_str(chunk);
                        }
                    }
                }
                Value::String(chunk) => text.push_str(chunk),
                _ => {}
            }
        }
        text
    }
}

impl Drop for Client {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn prompt(client: &mut Client, session: &str, submission: &str, text: &str) -> Value {
    client.request(
        "session/prompt",
        json!({
            "sessionId": session,
            "prompt": [{"type": "text", "text": text}],
            "_meta": {"submissionId": submission},
        }),
    )
}

// -- 1. history is read back -------------------------------------------------

/// The load that matters is after a restart: the process that wrote the history is gone,
/// so the only thing left to project from is the log.
#[test]
fn a_session_is_replayed_from_the_log_after_a_restart() {
    let root = temp_dir("replay");
    let script = write_script(&root, vec![ScriptedTurn::text("the first answer was this")]);

    // Process A writes the conversation and then dies.
    let session = {
        let mut client = Client::spawn(&root, &script, "allow");
        let session = client.handshake();
        let reply = prompt(&mut client, &session, "acp-replay-1", "what did I ask?");
        assert_eq!(
            reply["result"]["stopReason"],
            json!("end_turn"),
            "the turn that writes the history finishes: {reply}"
        );
        let live = Client::frames_of(&client.frames(&session), "agent_message_chunk");
        assert!(
            Client::text_of(&live).contains("the first answer"),
            "the live turn streamed its text"
        );
        let replayed = client
            .frames(&session)
            .iter()
            .filter(|update| update["_meta"]["replayed"] == json!(true))
            .count();
        assert_eq!(replayed, 0, "a live turn replays nothing");
        session
    };

    // Process B never called `session/new`: this session exists only in the log.
    let mut client = Client::spawn(&root, &script, "allow");
    let init = client.request(
        "initialize",
        json!({"protocolVersion": 1, "clientCapabilities": {"terminal": false}}),
    );
    assert_eq!(init["result"]["protocolVersion"], json!(1));
    let loaded = client.request("session/load", json!({"sessionId": session}));
    // The reply names no session: ACP's `LoadSessionResponse` declares `modes`,
    // `configOptions` and `_meta`, and this client named the session in the request. What ties
    // the reply to *this* session is below — the replay arrives under the id the request gave,
    // and its count is the reply's own count.
    let result = loaded["result"]
        .as_object()
        .unwrap_or_else(|| panic!("the load was answered: {loaded}"));
    for key in result.keys() {
        assert!(
            ["modes", "configOptions", "_meta"].contains(&key.as_str()),
            "`{key}` is not a key `LoadSessionResponse` declares: {loaded}"
        );
    }
    assert_eq!(
        loaded["result"]["_meta"]["replayed"],
        json!(true),
        "history was sent, so the reply must say so: {loaded}"
    );
    assert_eq!(
        loaded["result"]["_meta"]["messages"],
        json!(2),
        "one user message and one assistant body: {loaded}"
    );
    assert_eq!(loaded["result"]["_meta"]["userMessages"], json!(1));
    assert_eq!(loaded["result"]["_meta"]["agentMessages"], json!(1));
    assert_eq!(
        loaded["result"]["_meta"]["truncated"],
        json!(false),
        "a two-message conversation is not truncated: {loaded}"
    );

    let frames = client.frames(&session);
    let replays: Vec<Value> = frames
        .iter()
        .filter(|update| update["_meta"]["replayed"] == json!(true))
        .cloned()
        .collect();
    assert_eq!(
        replays.len(),
        2,
        "the reply's count and the frames on the wire must agree: {frames:?}"
    );
    assert_eq!(replays[0]["sessionUpdate"], json!("user_message_chunk"));
    assert!(
        Client::text_of(&replays[..1]).contains("what did I ask?"),
        "the person's own words come back: {:?}",
        replays[0]
    );
    assert_eq!(replays[1]["sessionUpdate"], json!("agent_message_chunk"));
    assert!(
        Client::text_of(&replays[1..]).contains("the first answer was this"),
        "the assistant body comes back: {:?}",
        replays[1]
    );
    let first_sequence = replays[0]["_meta"]["sequence"].as_u64().expect("sequence");
    let second_sequence = replays[1]["_meta"]["sequence"].as_u64().expect("sequence");
    assert!(
        first_sequence < second_sequence,
        "replay is in log order: {first_sequence} then {second_sequence}"
    );
    assert!(
        loaded["result"]["_meta"]["records"]
            .as_u64()
            .expect("records")
            >= 2,
        "the reply counts the records it read: {loaded}"
    );
    let _ = std::fs::remove_dir_all(root);
}

// -- 2. a tool call has a beginning and an end -------------------------------

#[test]
fn a_tool_call_travels_from_pending_to_completed() {
    let root = temp_dir("tool-success");
    let target = root.join("workspace").join("handled.txt");
    let content = "written by the tool\n";
    let script = write_script(
        &root,
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".into(),
                arguments: json!({
                    "path": pet_kernel::paths::display_path(&target),
                    "content": content,
                }),
                delay_ms: None,
            }]),
            ScriptedTurn::text("wrote it"),
        ],
    );
    let mut client = Client::spawn(&root, &script, "allow");
    let session = client.handshake();
    let reply = prompt(&mut client, &session, "acp-tool-1", "write the file");
    assert_eq!(reply["result"]["stopReason"], json!("end_turn"), "{reply}");

    let frames = client.frames(&session);
    let begins = Client::frames_of(&frames, "tool_call");
    assert_eq!(
        begins.len(),
        1,
        "one call is one begin frame, got {frames:?}"
    );
    let begin = &begins[0];
    let tool_call_id = begin["toolCallId"].as_str().expect("a tool call id");
    assert!(
        !tool_call_id.is_empty(),
        "ACP requires a tool call id: {begin}"
    );
    assert_eq!(
        begin["status"],
        json!("pending"),
        "the record is written before the permission decision: {begin}"
    );
    assert_eq!(begin["name"], json!("fs.write"));
    assert_eq!(
        begin["kind"],
        json!("edit"),
        "a write is ACP's `edit` kind: {begin}"
    );
    assert!(
        begin["title"]
            .as_str()
            .expect("a title")
            .contains("fs.write"),
        "the title names the tool: {begin}"
    );
    assert!(
        begin["title"]
            .as_str()
            .expect("title")
            .contains("handled.txt"),
        "and the target it will touch: {begin}"
    );
    assert_eq!(
        begin["rawInput"]["content"],
        json!(content),
        "the arguments travel with the begin frame: {begin}"
    );
    assert_eq!(begin["_meta"]["argumentsInline"], json!(true));

    let updates = Client::frames_of(&frames, "tool_call_update");
    let running = updates
        .iter()
        .find(|update| update["status"] == json!("in_progress"))
        .unwrap_or_else(|| panic!("a started call must be visible as running: {frames:?}"));
    assert_eq!(running["toolCallId"], json!(tool_call_id));
    let ended = updates
        .iter()
        .find(|update| update["status"] == json!("completed"))
        .unwrap_or_else(|| panic!("a finished call must be visible as completed: {frames:?}"));
    assert_eq!(ended["toolCallId"], json!(tool_call_id));
    assert_eq!(ended["_meta"]["outcome"], json!("succeeded"));
    assert_eq!(ended["content"][0]["type"], json!("content"));
    assert_eq!(ended["content"][0]["content"]["type"], json!("text"));
    assert!(
        !Client::text_of(std::slice::from_ref(ended)).is_empty(),
        "the end frame says what the tool reported: {ended}"
    );

    // The order the client saw, not just the set: begin, run, end.
    let order: Vec<String> = frames
        .iter()
        .filter(|update| {
            update["sessionUpdate"] == json!("tool_call")
                || update["sessionUpdate"] == json!("tool_call_update")
        })
        .map(|update| update["status"].as_str().unwrap_or_default().to_string())
        .collect();
    assert_eq!(
        order,
        vec!["pending", "in_progress", "completed"],
        "a call is pending, then running, then finished: {frames:?}"
    );
    assert!(
        std::fs::read_to_string(&target).expect("the tool wrote the file") == content,
        "the recorded call is the call that ran"
    );
    let _ = std::fs::remove_dir_all(root);
}

// -- 3. a failed tool is not only a beginning --------------------------------

#[test]
fn a_denied_tool_ends_as_failed_and_not_as_a_dangling_begin() {
    let root = temp_dir("tool-failed");
    let target = root.join("workspace").join("refused.txt");
    let script = write_script(
        &root,
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".into(),
                arguments: json!({
                    "path": pet_kernel::paths::display_path(&target),
                    "content": "must not be written\n",
                }),
                delay_ms: None,
            }]),
            ScriptedTurn::text("the write was refused"),
        ],
    );
    let mut client = Client::spawn(&root, &script, "deny");
    let session = client.handshake();
    let reply = prompt(&mut client, &session, "acp-tool-2", "write the file");
    assert_eq!(
        reply["result"]["stopReason"],
        json!("end_turn"),
        "a refused tool still lets the turn answer: {reply}"
    );

    let frames = client.frames(&session);
    let begins = Client::frames_of(&frames, "tool_call");
    assert_eq!(begins.len(), 1, "the call is on the record: {frames:?}");
    let tool_call_id = begins[0]["toolCallId"].as_str().expect("a tool call id");
    let ended = Client::frames_of(&frames, "tool_call_update")
        .into_iter()
        .find(|update| update["status"] == json!("failed"))
        .unwrap_or_else(|| {
            panic!(
                "a call that did not succeed must end as failed, not only as a begin: {frames:?}"
            )
        });
    assert_eq!(ended["toolCallId"], json!(tool_call_id));
    assert_eq!(
        ended["_meta"]["outcome"],
        json!("not_started"),
        "nothing ran, and the frame says which outcome it was: {ended}"
    );
    assert_eq!(
        ended["_meta"]["errorClass"],
        json!("permission_denied"),
        "the reason is the policy's, not an invented one: {ended}"
    );
    assert!(
        Client::text_of(std::slice::from_ref(&ended))
            .to_lowercase()
            .contains("deny"),
        "the end frame carries the refusal: {ended}"
    );
    assert!(
        !target.exists(),
        "a denied call must leave no side effect on disk"
    );
    let _ = std::fs::remove_dir_all(root);
}

// -- 4. replay writes nothing -----------------------------------------------

/// The proof is the log itself, read with the store's own read-only export: a replay that
/// wrote anything — a marker, a projection cache, a "last loaded" row — would move these
/// numbers.
#[test]
fn replaying_history_writes_nothing_to_the_store() {
    let root = temp_dir("read-only");
    let script = write_script(&root, vec![ScriptedTurn::text("an answer to keep")]);
    let mut client = Client::spawn(&root, &script, "allow");
    let session = client.handshake();
    let reply = prompt(&mut client, &session, "acp-ro-1", "remember this");
    assert_eq!(reply["result"]["stopReason"], json!("end_turn"), "{reply}");

    let before = pet_store::export_read_only(&root, 100_000).expect("read-only export");
    let before_ids: Vec<String> = before
        .records
        .iter()
        .map(|event| event.event_id.clone())
        .collect();
    assert!(
        before_ids.len() >= 3,
        "the turn wrote its records: {}",
        before_ids.len()
    );

    let loaded = client.request("session/load", json!({"sessionId": session}));
    assert_eq!(
        loaded["result"]["_meta"]["messages"],
        json!(2),
        "the replay really sent the history, so the assertion below is not vacuous: {loaded}"
    );

    let after = pet_store::export_read_only(&root, 100_000).expect("read-only export");
    let after_ids: Vec<String> = after
        .records
        .iter()
        .map(|event| event.event_id.clone())
        .collect();
    assert_eq!(
        before_ids, after_ids,
        "a replay is a read: the log must hold exactly the same records"
    );
    assert!(after.corrupt_rows.is_empty(), "and no record was disturbed");
    let _ = std::fs::remove_dir_all(root);
}
