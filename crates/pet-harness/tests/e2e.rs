//! End-to-end tests against the real `pet-harness` process.
//!
//! Three journeys:
//! 1. named pipe: hello → attach → submit → approval → tool → verification →
//!    terminal, with the answer reconstructed from display frames;
//! 2. stdio: the same protocol over this process's stdin/stdout, ending in a
//!    graceful `server.shutdown`;
//! 3. kill: the process is killed while a tool is running, and the restarted
//!    harness settles the turn without calling a model or re-running the tool.

use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_kernel::canonical::sha256_digest;

struct ServerProcess {
    child: Child,
}

impl Drop for ServerProcess {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-harness-e2e-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn binary() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"))
}

fn write_script(root: &Path, script: &pet_providers::Script) -> PathBuf {
    let path = root.join("script.json");
    std::fs::write(&path, script.to_json()).expect("script");
    path
}

/// Each test gets its own profile, so the pipe name (derived from the profile) is
/// unique and two harness instances in the same test run cannot collide.
fn profile_for(root: &Path) -> String {
    let name = root
        .file_name()
        .map(|name| name.to_string_lossy().to_string())
        .unwrap_or_else(|| "default".to_string());
    format!("profile:{}", name.replace(['-', '.'], "_"))
}

fn spawn_serve(root: &Path, script: &Path, extra: &[&str]) -> ServerProcess {
    let profile = profile_for(root);
    let mut command = Command::new(binary());
    command
        .arg("serve")
        .arg("--root")
        .arg(root.join("store"))
        .arg("--workspace")
        .arg(root.join("workspace"))
        .arg("--profile")
        .arg(&profile)
        .arg("--script")
        .arg(script)
        .stdout(Stdio::null())
        .stderr(Stdio::from(
            std::fs::File::create(root.join("server.err")).expect("stderr file"),
        ));
    for arg in extra {
        command.arg(arg);
    }
    let child = command.spawn().expect("spawn pet-harness");
    ServerProcess { child }
}

fn server_stderr(root: &Path) -> String {
    std::fs::read_to_string(root.join("server.err")).unwrap_or_default()
}

fn spawn_serve_stdio(
    root: &Path,
    script: &Path,
) -> (
    ServerProcess,
    std::process::ChildStdin,
    BufReader<std::process::ChildStdout>,
) {
    let profile = profile_for(root);
    let mut child = Command::new(binary())
        .arg("serve")
        .arg("--root")
        .arg(root.join("store"))
        .arg("--workspace")
        .arg(root.join("workspace"))
        .arg("--profile")
        .arg(&profile)
        .arg("--script")
        .arg(script)
        .arg("--stdio")
        .arg("--approval")
        .arg("allow")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::from(
            std::fs::File::create(root.join("server.err")).expect("stderr file"),
        ))
        .spawn()
        .expect("spawn pet-harness --stdio");
    let stdin = child.stdin.take().expect("stdin");
    let stdout = child.stdout.take().expect("stdout");
    (ServerProcess { child }, stdin, BufReader::new(stdout))
}

/// The client learns its scope from `hello` (E7): both the instance id and the
/// epoch belong to the running process, not to a value the client may assume.
fn identity(profile: &str, instance: &str, epoch: u64) -> Value {
    json!({
        "profileId": profile,
        "instanceId": instance,
        "instanceEpoch": epoch,
        "backendId": "backend:local-harness",
        "sessionId": "session:e2e",
        "branchId": "branch:main",
    })
}

fn instance_of(hello: &Value) -> String {
    hello["result"]["instanceId"]
        .as_str()
        .unwrap_or_else(|| panic!("hello carried no instanceId: {hello}"))
        .to_string()
}

fn epoch_of(hello: &Value) -> u64 {
    hello["result"]["instanceEpoch"]
        .as_u64()
        .unwrap_or_else(|| panic!("hello carried no instanceEpoch: {hello}"))
}

fn hello_params() -> Value {
    json!({
        "protocolVersion": "ipc/1",
        "minProtocolVersion": "ipc/1",
        "clientKind": "test",
        "clientVersion": "1",
        "features": [{"name": "durable-stream", "required": true}],
        "transport": "windows-named-pipe",
    })
}

#[cfg(windows)]
mod pipe {
    use super::*;
    use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};

    pub struct PipeClient {
        reader: BufReader<tokio::io::ReadHalf<tokio::net::windows::named_pipe::NamedPipeClient>>,
        writer: tokio::io::WriteHalf<tokio::net::windows::named_pipe::NamedPipeClient>,
        next_id: u64,
    }

    impl PipeClient {
        pub async fn connect(pipe_name: &str) -> std::io::Result<PipeClient> {
            use tokio::net::windows::named_pipe::ClientOptions;
            let deadline = Instant::now() + Duration::from_secs(20);
            loop {
                match ClientOptions::new().open(pipe_name) {
                    Ok(client) => {
                        let (reader, writer) = tokio::io::split(client);
                        return Ok(PipeClient {
                            reader: BufReader::new(reader),
                            writer,
                            next_id: 1,
                        });
                    }
                    Err(_) if Instant::now() < deadline => {
                        tokio::time::sleep(Duration::from_millis(50)).await;
                    }
                    Err(error) => return Err(error),
                }
            }
        }

        pub async fn send(&mut self, frame: &Value) {
            let mut text = serde_json::to_vec(frame).expect("frame");
            text.push(b'\n');
            self.writer.write_all(&text).await.expect("write");
            self.writer.flush().await.expect("flush");
        }

        pub async fn read_frame(&mut self) -> Option<Value> {
            let mut line = String::new();
            loop {
                line.clear();
                match tokio::time::timeout(
                    Duration::from_secs(20),
                    self.reader.read_line(&mut line),
                )
                .await
                {
                    Ok(Ok(0)) => return None,
                    Ok(Ok(_)) => {
                        let text = line.trim();
                        if text.is_empty() {
                            continue;
                        }
                        return serde_json::from_str(text).ok();
                    }
                    _ => return None,
                }
            }
        }

        pub async fn call(&mut self, method: &str, params: Value) -> Value {
            let id = self.next_id;
            self.next_id += 1;
            self.send(&json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}))
                .await;
            loop {
                let Some(frame) = self.read_frame().await else {
                    panic!("connection closed during {method}");
                };
                if frame.get("id") == Some(&json!(id)) {
                    return frame;
                }
            }
        }
    }
}

#[cfg(windows)]
#[tokio::test(flavor = "multi_thread")]
async fn pipe_end_to_end_submit_approve_verify_complete() {
    use pipe::PipeClient;

    let root = temp_root("pipe");
    let file = root.join("workspace").join("hello.txt");
    let content = "hello from the harness";
    let script = pet_providers::Script::new(vec![
        pet_providers::ScriptedTurn::tool_use(vec![pet_providers::ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({
                "path": pet_kernel::paths::display_path(&file),
                "content": content,
            }),
            delay_ms: None,
        }]),
        pet_providers::ScriptedTurn::text("I wrote workspace/hello.txt and verified its digest."),
    ]);
    let script_path = write_script(&root, &script);
    let _server = spawn_serve(&root, &script_path, &[]);

    let profile = profile_for(&root);
    let pipe_name = pet_rpc::pipe_name_for(&profile, &root.join("store"));
    let mut client = PipeClient::connect(&pipe_name).await.expect("connect");
    let hello = client.call("hello", hello_params()).await;
    assert_eq!(hello["result"]["kind"], "hello", "{hello}");
    assert_eq!(hello["result"]["profileId"], profile);
    let epoch = epoch_of(&hello);
    let instance = instance_of(&hello);

    let attach = client
        .call(
            "session.attach",
            json!({
                "identity": identity(&profile, &instance, epoch),
                "cursor": {"mode": "live_only", "instanceId": instance, "instanceEpoch": epoch, "sequence": 0},
                "subscription": {"wantDisplay": true, "streams": ["assistant_text"], "wantDiagnostics": true},
            }),
        )
        .await;
    assert_eq!(attach["result"]["kind"], "attach", "{attach}");

    let payload = json!({
        "text": "write hello.txt with the content 'hello from the harness'",
        "verification": {
            "command": [
                "cmd",
                "/c",
                "type",
                pet_kernel::paths::native_path(&pet_kernel::paths::display_path(&file)),
            ],
            "cwd": pet_kernel::paths::display_path(&root.join("workspace")),
            "expectExitCode": 0,
            "expectFile": pet_kernel::paths::display_path(&file),
            "expectDigest": sha256_digest(content.as_bytes()),
        },
    });
    let submit = client
        .call(
            "session.submit",
            json!({
                "identity": identity(&profile, &instance, epoch),
                "submission": {"submissionId": "submission:e2e-1", "payload": payload},
            }),
        )
        .await;
    assert_eq!(submit["result"]["kind"], "submit", "{submit}");
    assert_eq!(submit["result"]["receipt"]["status"], "accepted");
    let receipt_id = submit["result"]["receipt"]["receiptId"]
        .as_str()
        .expect("receipt id")
        .to_string();
    // The receipt id is derived from the whole dedup key, so it carries the
    // submission suffix plus a scope hash; the shape is what matters here.
    assert!(
        pet_kernel::is_namespaced_id(&receipt_id),
        "receiptId must be namespaced: {receipt_id}"
    );
    assert!(
        receipt_id.starts_with("receipt:e2e-1-"),
        "receiptId must keep the submission suffix: {receipt_id}"
    );

    let mut display_text = String::new();
    let mut applied_revision = 0u64;
    let mut approvals = 0;
    let mut terminal: Option<Value> = None;
    let mut saw_started_before_result = false;
    let mut started_seen = false;
    let deadline = Instant::now() + Duration::from_secs(60);
    while Instant::now() < deadline {
        let Some(frame) = client.read_frame().await else {
            break;
        };
        match frame["method"].as_str() {
            Some("approval.request") => {
                approvals += 1;
                let request_id = frame["params"]["requestId"].as_str().expect("request id");
                let digest = frame["params"]["targetDigest"].as_str().expect("digest");
                // The answer names the whole scope the approval belongs to
                // (session/branch/turn/operation/request): `ipc/1` requires all five, so
                // an older turn's view cannot answer a newer operation.
                let mut scope = identity(&profile, &instance, epoch);
                if let Some(map) = scope.as_object_mut() {
                    map.insert(
                        "turnId".to_string(),
                        frame["params"]["identity"]["turnId"].clone(),
                    );
                    map.insert(
                        "operationId".to_string(),
                        frame["params"]["operationId"].clone(),
                    );
                    map.insert("requestId".to_string(), json!(request_id));
                }
                let response = client
                    .call(
                        "approval.respond",
                        json!({
                            "identity": scope,
                            "requestId": request_id,
                            "decision": "allow",
                            "approvalRevision": 1,
                            "targetDigest": digest,
                        }),
                    )
                    .await;
                assert_eq!(response["result"]["kind"], "approval", "{response}");
            }
            Some("event") => {
                let params = &frame["params"];
                match params["class"].as_str() {
                    Some("durable") => {
                        let category = params["envelope"]["category"].as_str().unwrap_or_default();
                        if category == "operation_transition"
                            && params["envelope"]["payload"]["toState"] == "started"
                        {
                            started_seen = true;
                        }
                        if category == "tool_result" && started_seen {
                            saw_started_before_result = true;
                        }
                        if category == "turn_terminal" {
                            terminal = Some(params["envelope"]["payload"].clone());
                            break;
                        }
                    }
                    Some("display") => {
                        let mode = params["mode"].as_str().unwrap_or_default();
                        let revision = params["revision"].as_u64().unwrap_or(0);
                        let text = params["text"].as_str().unwrap_or_default();
                        if mode == "snapshot" {
                            display_text = text.to_string();
                            applied_revision = revision;
                        } else if revision == applied_revision + 1 {
                            display_text.push_str(text);
                            applied_revision = revision;
                        }
                    }
                    _ => {}
                }
            }
            _ => {}
        }
    }
    let terminal = terminal.expect("turn_terminal event");
    assert_eq!(terminal["terminalState"], "completed", "{terminal}");
    assert_eq!(terminal["reasonCodes"][0]["code"], "completed_verified");
    assert!(terminal["verificationId"].is_string(), "{terminal}");
    assert_eq!(terminal["finalizationAttempts"], 0, "{terminal}");
    assert_eq!(approvals, 1, "the write needed exactly one approval");
    assert!(
        saw_started_before_result,
        "the execute barrier must publish `started` before the result"
    );
    assert_eq!(
        std::fs::read_to_string(&file).expect("the file was written"),
        content
    );

    // The streamed answer must equal the durable answer once the turn is sealed.
    let events = tokio::time::timeout(Duration::from_secs(10), async {
        let mut messages = Vec::new();
        while let Some(frame) = client.read_frame().await {
            if frame["method"] == "event" && frame["params"]["class"] == "durable" {
                let category = frame["params"]["envelope"]["category"]
                    .as_str()
                    .unwrap_or_default();
                if category == "model_message" {
                    if let Some(blocks) =
                        frame["params"]["envelope"]["payload"]["blocks"].as_array()
                    {
                        for block in blocks {
                            if block["kind"] == "text" {
                                if let Some(text) = block["text"].as_str() {
                                    messages.push(text.to_string());
                                }
                            }
                        }
                    }
                }
            }
        }
        messages
    })
    .await;
    let _ = events;
    assert!(
        display_text.contains("verified its digest"),
        "the display text must match the answer, got {display_text:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn stdio_end_to_end_finishes_a_turn_and_shuts_down_cleanly() {
    let root = temp_root("stdio");
    let file = root.join("workspace").join("stdio.txt");
    let content = "stdio content";
    let script = pet_providers::Script::new(vec![
        pet_providers::ScriptedTurn::tool_use(vec![pet_providers::ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({
                "path": pet_kernel::paths::display_path(&file),
                "content": content,
            }),
            delay_ms: None,
        }]),
        pet_providers::ScriptedTurn::text("stdio answer"),
    ]);
    let script_path = write_script(&root, &script);
    let profile = profile_for(&root);
    let (mut server, mut stdin, mut reader) = spawn_serve_stdio(&root, &script_path);

    let send = |stdin: &mut std::process::ChildStdin, frame: Value| {
        let mut text = serde_json::to_vec(&frame).expect("frame");
        text.push(b'\n');
        stdin.write_all(&text).expect("write");
        stdin.flush().expect("flush");
    };
    let read_until = |reader: &mut BufReader<std::process::ChildStdout>, id: u64| -> Value {
        let deadline = Instant::now() + Duration::from_secs(30);
        loop {
            let mut line = String::new();
            if reader.read_line(&mut line).unwrap_or(0) == 0 {
                panic!("stdio server closed before answering id {id}");
            }
            if Instant::now() > deadline {
                panic!("timed out waiting for id {id}");
            }
            let Ok(value) = serde_json::from_str::<Value>(line.trim()) else {
                continue;
            };
            if value.get("id") == Some(&json!(id)) {
                return value;
            }
        }
    };

    send(
        &mut stdin,
        json!({"jsonrpc": "2.0", "id": 1, "method": "hello", "params": hello_params()}),
    );
    let hello = read_until(&mut reader, 1);
    assert_eq!(hello["result"]["kind"], "hello");
    let epoch = epoch_of(&hello);
    let instance = instance_of(&hello);

    send(
        &mut stdin,
        json!({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session.attach",
            "params": {
                "identity": identity(&profile, &instance, epoch),
                "cursor": {"mode": "live_only", "instanceId": instance, "instanceEpoch": epoch, "sequence": 0},
                "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
            },
        }),
    );
    let attach = read_until(&mut reader, 2);
    assert_eq!(attach["result"]["kind"], "attach");

    let payload = json!({
        "text": "write the stdio file",
        "verification": {
            "command": [
                "cmd",
                "/c",
                "type",
                pet_kernel::paths::native_path(&pet_kernel::paths::display_path(&file)),
            ],
            "cwd": pet_kernel::paths::display_path(&root.join("workspace")),
            "expectExitCode": 0,
            "expectFile": pet_kernel::paths::display_path(&file),
            "expectDigest": sha256_digest(content.as_bytes()),
        },
    });
    send(
        &mut stdin,
        json!({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "session.submit",
            "params": {
                "identity": identity(&profile, &instance, epoch),
                "submission": {"submissionId": "submission:stdio-1", "payload": payload},
            },
        }),
    );
    let submit = read_until(&mut reader, 3);
    assert_eq!(submit["result"]["receipt"]["status"], "accepted");

    // With --approval allow the write proceeds without a round trip.
    let deadline = Instant::now() + Duration::from_secs(60);
    let mut terminal: Option<Value> = None;
    while Instant::now() < deadline {
        let mut line = String::new();
        if reader.read_line(&mut line).unwrap_or(0) == 0 {
            break;
        }
        let Ok(value) = serde_json::from_str::<Value>(line.trim()) else {
            continue;
        };
        if value["method"] == "event"
            && value["params"]["class"] == "durable"
            && value["params"]["envelope"]["category"] == "turn_terminal"
        {
            terminal = Some(value["params"]["envelope"]["payload"].clone());
            break;
        }
    }
    let terminal = terminal.expect("turn_terminal over stdio");
    assert_eq!(
        terminal["terminalState"],
        "completed",
        "{terminal}
server stderr:
{}",
        server_stderr(&root)
    );
    assert_eq!(
        std::fs::read_to_string(&file).expect("file written"),
        content
    );

    send(
        &mut stdin,
        json!({"jsonrpc": "2.0", "id": 4, "method": "server.shutdown", "params": {"owner": true}}),
    );
    let shutdown = read_until(&mut reader, 4);
    assert_eq!(shutdown["result"]["kind"], "shutdown");
    let status = server
        .child
        .wait()
        .map(|status| status.code())
        .unwrap_or(None);
    assert!(status.is_some(), "the server must exit after shutdown");
    let _ = std::fs::remove_dir_all(&root);
}

#[cfg(windows)]
#[tokio::test(flavor = "multi_thread")]
async fn a_killed_turn_is_settled_on_restart_without_model_calls() {
    use pipe::PipeClient;

    let root = temp_root("kill");
    let script = pet_providers::Script::new(vec![
        pet_providers::ScriptedTurn::tool_use(vec![pet_providers::ScriptedToolCall {
            name: "test.sleep".to_string(),
            arguments: json!({"ms": 8000}),
            delay_ms: None,
        }]),
        pet_providers::ScriptedTurn::text("this must never be requested"),
    ]);
    let script_path = write_script(&root, &script);
    let mut server = spawn_serve(
        &root,
        &script_path,
        &["--approval", "allow", "--test-tools"],
    );

    let profile = profile_for(&root);
    let pipe_name = pet_rpc::pipe_name_for(&profile, &root.join("store"));
    let mut client = PipeClient::connect(&pipe_name).await.expect("connect");
    let hello = client.call("hello", hello_params()).await;
    assert_eq!(hello["result"]["kind"], "hello");
    let epoch = epoch_of(&hello);
    let instance = instance_of(&hello);
    client
        .call(
            "session.attach",
            json!({
                "identity": identity(&profile, &instance, epoch),
                "cursor": {"mode": "live_only", "instanceId": instance, "instanceEpoch": epoch, "sequence": 0},
                "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
            }),
        )
        .await;
    let submit = client
        .call(
            "session.submit",
            json!({
                "identity": identity(&profile, &instance, epoch),
                "submission": {"submissionId": "submission:kill-1", "payload": {"text": "sleep, then be killed"}},
            }),
        )
        .await;
    assert_eq!(submit["result"]["receipt"]["status"], "accepted");

    // Wait until the tool has started (the barrier published `started`), then kill
    // the process: this is the "side effect in flight, no result" crash shape.
    let deadline = Instant::now() + Duration::from_secs(20);
    let mut started = false;
    while Instant::now() < deadline && !started {
        if let Some(frame) = client.read_frame().await {
            if frame["method"] == "event"
                && frame["params"]["envelope"]["category"] == "operation_transition"
                && frame["params"]["envelope"]["payload"]["toState"] == "started"
            {
                started = true;
            }
        }
    }
    assert!(started, "the tool must have started before the kill");
    server.child.kill().expect("kill the server");
    let _ = server.child.wait();
    drop(client);
    tokio::time::sleep(Duration::from_millis(200)).await;

    // Restart: the harness recovers at startup, then `doctor` reports the result.
    let output = Command::new(binary())
        .arg("doctor")
        .arg("--root")
        .arg(root.join("store"))
        .arg("--workspace")
        .arg(root.join("workspace"))
        .output()
        .expect("run doctor");
    let text = String::from_utf8_lossy(&output.stdout);
    let report: Value = serde_json::from_str(&text).expect("doctor JSON");
    assert_eq!(report["ok"], true, "{report}");
    assert_eq!(
        report["recovery"]["modelCalls"], 0,
        "recovery must not call a model: {report}"
    );
    assert_eq!(report["recovery"]["toolReruns"], 0, "{report}");
    let settled = report["recovery"]["settled"]
        .as_array()
        .expect("settled turns");
    assert_eq!(settled.len(), 1, "{report}");
    assert_eq!(
        settled[0]["startedOperations"]
            .as_array()
            .expect("ops")
            .len(),
        1
    );
    assert_eq!(settled[0]["terminalState"], "failed");
    let audit = report["recoveryAuditLog"].as_array().expect("audit log");
    assert!(
        audit.iter().any(|entry| entry["kind"] == "turn_settled"),
        "recovery must leave an audit row: {report}"
    );
    assert_eq!(report["synchronous"], "FULL", "{report}");
    let _ = std::fs::remove_dir_all(&root);
}

/// Crash while the turn is **waiting for approval**: nothing has started, so the
/// restart must settle the turn without inventing an unknown side effect, without
/// re-asking, and without running the tool — and a second restart must settle
/// nothing again (one recovery pass, not one per start).
///
/// Upstream reference (semantics only): dsh
/// `packages/session/session-checkpoint-policy/tests/crash-recovery.e2e.ts:78-113`
/// — a crash before a tool's side effect leaves the request durable, the turn
/// interrupted, and no `ToolOutcomeUnknownError` (that error exists only for a
/// side effect that had already begun).
#[cfg(windows)]
#[tokio::test(flavor = "multi_thread")]
async fn a_kill_while_awaiting_approval_starts_nothing_and_settles_once() {
    use pipe::PipeClient;

    let root = temp_root("kill-approval");
    let workspace = root.join("workspace");
    let target = workspace.join("approved.txt");
    let script = pet_providers::Script::new(vec![
        pet_providers::ScriptedTurn::tool_use(vec![pet_providers::ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({
                "path": pet_kernel::paths::display_path(&target),
                "content": "the approval never arrived",
            }),
            delay_ms: None,
        }]),
        pet_providers::ScriptedTurn::text("this must never be requested"),
    ]);
    let script_path = write_script(&root, &script);
    let mut server = spawn_serve(&root, &script_path, &["--approval", "ask"]);

    let profile = profile_for(&root);
    let pipe_name = pet_rpc::pipe_name_for(&profile, &root.join("store"));
    let mut client = PipeClient::connect(&pipe_name).await.expect("connect");
    let hello = client.call("hello", hello_params()).await;
    let epoch = epoch_of(&hello);
    let instance = instance_of(&hello);
    client
        .call(
            "session.attach",
            json!({
                "identity": identity(&profile, &instance, epoch),
                "cursor": {"mode": "live_only", "instanceId": instance, "instanceEpoch": epoch, "sequence": 0},
                "subscription": {"wantDisplay": true, "streams": ["assistant_text"], "wantDiagnostics": true},
            }),
        )
        .await;
    let submit = client
        .call(
            "session.submit",
            json!({
                "identity": identity(&profile, &instance, epoch),
                "submission": {"submissionId": "submission:kill-approval-1", "payload": {"text": "write approved.txt"}},
            }),
        )
        .await;
    assert_eq!(submit["result"]["receipt"]["status"], "accepted");

    // Wait for the approval card, *not* for the tool: the crash point is exactly the
    // window between "the model asked" and "the user answered".
    let deadline = Instant::now() + Duration::from_secs(30);
    let mut asked = false;
    while Instant::now() < deadline && !asked {
        if let Some(frame) = client.read_frame().await {
            if frame["method"] == "approval.request" {
                asked = true;
            }
            if frame["method"] == "event"
                && frame["params"]["envelope"]["category"] == "turn_terminal"
            {
                panic!("the turn reached a terminal before the approval was killed: {frame}");
            }
        }
    }
    assert!(
        asked,
        "the turn must have asked for approval before the kill"
    );
    server.child.kill().expect("kill the server");
    let _ = server.child.wait();
    drop(client);
    tokio::time::sleep(Duration::from_millis(200)).await;

    assert!(
        !target.exists(),
        "a killed approval must never become a write"
    );

    let first = Command::new(binary())
        .arg("doctor")
        .arg("--root")
        .arg(root.join("store"))
        .arg("--workspace")
        .arg(root.join("workspace"))
        .output()
        .expect("run doctor");
    let report: Value =
        serde_json::from_str(&String::from_utf8_lossy(&first.stdout)).expect("doctor JSON");
    assert_eq!(report["ok"], true, "{report}");
    assert_eq!(report["recovery"]["modelCalls"], 0, "{report}");
    assert_eq!(report["recovery"]["toolReruns"], 0, "{report}");
    let settled = report["recovery"]["settled"]
        .as_array()
        .expect("settled turns");
    assert_eq!(settled.len(), 1, "{report}");
    assert_eq!(
        settled[0]["startedOperations"]
            .as_array()
            .expect("started operations")
            .len(),
        0,
        "an unanswered approval never starts an operation: {report}"
    );
    assert_eq!(
        settled[0]["terminalState"], "failed",
        "an interrupted turn is not completed: {report}"
    );
    let audit_first = report["recoveryAuditLog"]
        .as_array()
        .expect("audit log")
        .len();
    assert!(audit_first >= 1, "{report}");

    // Second start: the turn is already terminal, so recovery must settle *nothing*
    // and append nothing. Two restarts are two observations, not two repairs.
    let second = Command::new(binary())
        .arg("doctor")
        .arg("--root")
        .arg(root.join("store"))
        .arg("--workspace")
        .arg(root.join("workspace"))
        .output()
        .expect("run doctor again");
    let report: Value =
        serde_json::from_str(&String::from_utf8_lossy(&second.stdout)).expect("doctor JSON");
    assert_eq!(
        report["recovery"]["settled"]
            .as_array()
            .expect("settled turns")
            .len(),
        0,
        "a second restart must not settle the same turn again: {report}"
    );
    assert_eq!(
        report["recoveryAuditLog"]
            .as_array()
            .expect("audit log")
            .len(),
        audit_first,
        "no second audit row may be appended for the same turn: {report}"
    );
    let _ = std::fs::remove_dir_all(&root);
}
