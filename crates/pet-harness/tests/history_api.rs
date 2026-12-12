//! History discovery and content reads against the real `pet-harness` process.
//!
//! These two journeys are the reason `session.list` and `blob.read` exist:
//! 1. after a restart the process cannot see, in memory, what it wrote before —
//!    the only way to find that history is to ask the store;
//! 2. a `user_intent` carries its text only behind `contentRef`, so without a
//!    content read the正文 a user typed can never be shown again.
//!
//! Everything here runs the real store, the real blob files and the real hash
//! check; nothing is stubbed.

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
        "pet-harness-history-{label}-{}-{}",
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

fn profile_for(root: &Path) -> String {
    let name = root
        .file_name()
        .map(|name| name.to_string_lossy().to_string())
        .unwrap_or_else(|| "default".to_string());
    format!("profile:{}", name.replace(['-', '.'], "_"))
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

fn server_stderr(root: &Path) -> String {
    std::fs::read_to_string(root.join("server.err")).unwrap_or_default()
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

fn identity(profile: &str, instance: &str, epoch: u64, session: &str) -> Value {
    json!({
        "profileId": profile,
        "instanceId": instance,
        "instanceEpoch": epoch,
        "backendId": "backend:local-harness",
        "sessionId": session,
        "branchId": "branch:main",
    })
}

fn scope(profile: &str) -> Value {
    json!({"profileId": profile, "backendId": "backend:local-harness"})
}

fn send(stdin: &mut std::process::ChildStdin, frame: Value) {
    let mut text = serde_json::to_vec(&frame).expect("frame");
    text.push(b'\n');
    stdin.write_all(&text).expect("write");
    stdin.flush().expect("flush");
}

fn read_until(reader: &mut BufReader<std::process::ChildStdout>, id: u64) -> Value {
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
}

/// Reads frames until the turn's terminal arrives, and returns it. Notification
/// frames for other requests are skipped, which is what a real client does.
fn wait_for_terminal(reader: &mut BufReader<std::process::ChildStdout>) -> Value {
    let deadline = Instant::now() + Duration::from_secs(60);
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
            return value["params"]["envelope"]["payload"].clone();
        }
    }
    panic!("no turn_terminal arrived");
}

/// One request/response round trip on an already-handshaked stdio connection.
fn call(
    stdin: &mut std::process::ChildStdin,
    reader: &mut BufReader<std::process::ChildStdout>,
    id: u64,
    method: &str,
    params: Value,
) -> Value {
    send(
        stdin,
        json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}),
    );
    read_until(reader, id)
}

fn script_path(root: &Path, file: &Path) -> PathBuf {
    let content = "history file content";
    let script = pet_providers::Script::new(vec![
        pet_providers::ScriptedTurn::tool_use(vec![pet_providers::ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({
                "path": pet_kernel::paths::display_path(file),
                "content": content,
            }),
            delay_ms: None,
        }]),
        pet_providers::ScriptedTurn::text("写好了"),
    ]);
    let path = root.join("script.json");
    std::fs::write(&path, script.to_json()).expect("script");
    path
}

fn write_payload(root: &Path, file: &Path, text: &str) -> Value {
    json!({
        "text": text,
        "verification": {
            "command": [
                "cmd",
                "/c",
                "type",
                pet_kernel::paths::native_path(&pet_kernel::paths::display_path(file)),
            ],
            "cwd": pet_kernel::paths::display_path(&root.join("workspace")),
            "expectExitCode": 0,
            "expectFile": pet_kernel::paths::display_path(file),
            "expectDigest": sha256_digest(b"history file content"),
        },
    })
}

/// Runs one turn to completion and returns `(profile, user_text_digest)`.
fn run_one_turn(root: &Path, text: &str) -> String {
    let file = root.join("workspace").join("history.txt");
    let script = script_path(root, &file);
    let profile = profile_for(root);
    let (mut server, mut stdin, mut reader) = spawn_serve_stdio(root, &script);

    let hello = call(&mut stdin, &mut reader, 1, "hello", hello_params());
    let instance = hello["result"]["instanceId"]
        .as_str()
        .expect("instanceId")
        .to_string();
    let epoch = hello["result"]["instanceEpoch"].as_u64().expect("epoch");

    let attach = call(
        &mut stdin,
        &mut reader,
        2,
        "session.attach",
        json!({
            "identity": identity(&profile, &instance, epoch, "session:history"),
            "cursor": {"mode": "live_only", "instanceId": instance, "instanceEpoch": epoch, "sequence": 0},
            "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
        }),
    );
    assert_eq!(attach["result"]["kind"], "attach", "{attach}");

    let submit = call(
        &mut stdin,
        &mut reader,
        3,
        "session.submit",
        json!({
            "identity": identity(&profile, &instance, epoch, "session:history"),
            "submission": {
                "submissionId": "submission:history-1",
                "payload": write_payload(root, &file, text),
            },
        }),
    );
    assert_eq!(
        submit["result"]["receipt"]["status"],
        "accepted",
        "{submit}
server stderr:
{}",
        server_stderr(root)
    );

    let terminal = wait_for_terminal(&mut reader);
    assert_eq!(
        terminal["terminalState"],
        "completed",
        "{terminal}
server stderr:
{}",
        server_stderr(root)
    );

    // The user intent is on the wire with a contentRef and no text of its own,
    // which is exactly why the digest has to be read back through `blob.read`.
    let digest = user_intent_digest(&mut stdin, &mut reader, &profile, &instance, epoch);
    let read = call(
        &mut stdin,
        &mut reader,
        5,
        "blob.read",
        json!({"scope": {"profileId": profile}, "digest": digest}),
    );
    assert_eq!(read["result"]["text"], text, "{read}");
    assert_eq!(read["result"]["complete"], true, "{read}");

    let shutdown = call(
        &mut stdin,
        &mut reader,
        6,
        "server.shutdown",
        json!({"owner": true}),
    );
    assert_eq!(shutdown["result"]["kind"], "shutdown");
    assert!(
        server.child.wait().is_ok(),
        "the server must exit after shutdown"
    );
    digest
}

fn user_intent_digest(
    stdin: &mut std::process::ChildStdin,
    reader: &mut BufReader<std::process::ChildStdout>,
    profile: &str,
    instance: &str,
    epoch: u64,
) -> String {
    let fetch = call(
        stdin,
        reader,
        4,
        "event.fetch",
        json!({
            "identity": identity(profile, instance, epoch, "session:history"),
            "fromSequence": 1,
            "limitEvents": 100,
        }),
    );
    let events = fetch["result"]["events"]
        .as_array()
        .unwrap_or_else(|| panic!("no events in fetch: {fetch}"));
    for event in events {
        let envelope = &event["envelope"];
        if envelope["category"] != "user_intent" {
            continue;
        }
        let content_ref = &envelope["payload"]["contentRef"];
        let digest = content_ref["digest"]
            .as_str()
            .unwrap_or_else(|| panic!("user_intent without contentRef: {envelope}"));
        assert_eq!(content_ref["blobId"], format!("blob:{digest}"));
        assert!(
            envelope["payload"].get("text").is_none(),
            "the intent must not repeat its text: {envelope}"
        );
        return digest.to_string();
    }
    panic!("no user_intent in the log");
}

#[test]
fn a_restart_finds_the_earlier_session_and_reads_its_content_back() {
    let root = temp_root("restart");
    let profile = profile_for(&root);
    let text = "改一下日期：把这句话写进 history.txt";
    let digest = run_one_turn(&root, text);

    // Second process, same profile and store: nothing of the first process survives
    // in memory, so anything found here came from the store.
    let file = root.join("workspace").join("history.txt");
    let script = script_path(&root, &file);
    let (server, mut stdin, mut reader) = spawn_serve_stdio(&root, &script);
    let hello = call(&mut stdin, &mut reader, 1, "hello", hello_params());
    assert_eq!(hello["result"]["kind"], "hello");

    let listing = call(
        &mut stdin,
        &mut reader,
        2,
        "session.list",
        json!({"scope": scope(&profile)}),
    );
    let sessions = listing["result"]["sessions"]
        .as_array()
        .unwrap_or_else(|| panic!("no listing: {listing}"));
    let entry = sessions
        .iter()
        .find(|entry| entry["sessionId"] == "session:history")
        .unwrap_or_else(|| panic!("the earlier session is not discoverable: {listing}"));
    assert_eq!(entry["branchId"], "branch:main");
    assert!(
        entry["lastSequence"].as_u64().unwrap_or(0) >= 1,
        "the listing must report the durable watermark: {entry}"
    );
    assert!(entry["eventCount"].as_u64().unwrap_or(0) >= 1, "{entry}");
    let terminal = &entry["terminal"];
    assert_eq!(terminal["terminalState"], "completed", "{entry}");
    assert!(pet_kernel::is_namespaced_id(
        terminal["turnId"].as_str().unwrap_or("")
    ));
    assert_eq!(listing["result"]["hasMore"], false);
    assert_eq!(listing["result"]["nextCursor"], Value::Null);

    // The content address still resolves after the restart, with the hash checked
    // again on this side.
    let read = call(
        &mut stdin,
        &mut reader,
        3,
        "blob.read",
        json!({"scope": {"profileId": profile}, "digest": digest}),
    );
    assert_eq!(read["result"]["text"], text, "{read}");
    assert_eq!(read["result"]["hashVerified"], true);
    assert_eq!(read["result"]["totalBytes"], text.len());

    // A digest no event references is refused: this is not a store read.
    let unreferenced = sha256_digest(b"never referenced anywhere");
    let refused = call(
        &mut stdin,
        &mut reader,
        4,
        "blob.read",
        json!({"scope": {"profileId": profile}, "digest": unreferenced}),
    );
    assert_eq!(refused["error"]["code"], -32602, "{refused}");
    assert_eq!(refused["error"]["data"]["reason"], "blob_not_referenced");

    // Another profile is refused rather than answered with an empty page.
    let denied = call(
        &mut stdin,
        &mut reader,
        5,
        "session.list",
        json!({"scope": {"profileId": "profile:somebody-else", "backendId": "backend:local-harness"}}),
    );
    assert_eq!(denied["error"]["code"], -32041, "{denied}");
    assert_eq!(denied["error"]["data"]["reason"], "profile_scope_denied");

    let _ = call(
        &mut stdin,
        &mut reader,
        6,
        "server.shutdown",
        json!({"owner": true}),
    );
    // Drop the process before removing the store: on Windows an open store keeps
    // its files locked, and a swallowed error would leave the directory behind.
    drop(stdin);
    drop(reader);
    drop(server);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_tampered_blob_is_a_storage_fault_and_never_a_short_body() {
    let root = temp_root("tamper");
    let profile = profile_for(&root);
    let digest = run_one_turn(&root, "这句话的正文必须能从事件里读回来");

    // Damage the landed bytes the way a bad disk would: the address no longer
    // matches its content.
    let hex = digest.strip_prefix("sha256:").expect("sha256 digest");
    let path = root
        .join("store")
        .join("blobs")
        .join("sha256")
        .join(&hex[0..2])
        .join(hex);
    assert!(path.is_file(), "the blob must exist at {}", path.display());
    std::fs::write(&path, b"tampered").expect("tamper with the blob");

    let file = root.join("workspace").join("history.txt");
    let script = script_path(&root, &file);
    let (server, mut stdin, mut reader) = spawn_serve_stdio(&root, &script);
    let _hello = call(&mut stdin, &mut reader, 1, "hello", hello_params());

    let response = call(
        &mut stdin,
        &mut reader,
        2,
        "blob.read",
        json!({"scope": {"profileId": profile}, "digest": digest}),
    );
    assert_eq!(
        response["error"]["code"], -32603,
        "a body that does not hash to its address must be a storage fault: {response}"
    );
    assert_eq!(
        response["error"]["data"]["storageCode"], "blob_missing",
        "{response}"
    );
    assert!(response.get("result").is_none(), "{response}");

    // The same connection still answers the listing: one damaged blob does not
    // take the history surface down with it.
    let listing = call(
        &mut stdin,
        &mut reader,
        3,
        "session.list",
        json!({"scope": scope(&profile)}),
    );
    assert_eq!(listing["result"]["kind"], "sessionList", "{listing}");

    let _ = call(
        &mut stdin,
        &mut reader,
        4,
        "server.shutdown",
        json!({"owner": true}),
    );
    drop(stdin);
    drop(reader);
    drop(server);
    let _ = std::fs::remove_dir_all(&root);
}
