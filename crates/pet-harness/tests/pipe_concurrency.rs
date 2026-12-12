//! Several clients on one endpoint, against the real `pet-harness serve` process.
//!
//! The endpoint is one named pipe per profile. Three clients attach concurrently,
//! each submits and cancels its own turn, one of them drops its connection, and the
//! other two must still receive their own terminal events while the service keeps
//! running. A second *server* for the same profile must be refused: unique creation
//! is what makes "one endpoint" true, and it is not the same thing as "one client".
//!
//! Every client here is a separate connection with its own OS pipe handle, talking
//! the real protocol; nothing is mocked. Windows-only: it drives the named-pipe
//! transport.

#![cfg(windows)]

use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

struct ServerProcess {
    child: Child,
}

impl Drop for ServerProcess {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

fn binary() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_pet-harness"))
}

fn temp_root(label: &str) -> PathBuf {
    static COUNTER: AtomicUsize = AtomicUsize::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-harness-multi-{label}-{}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis(),
        COUNTER.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

/// Every turn calls the slow tool, so a cancel always lands while a tool runs.
fn slow_script() -> Value {
    let turn = json!({
        "text": "",
        "toolCalls": [{"name": "test.sleep", "arguments": {"ms": 8000}}],
        "finishReason": "tool_use",
        "chunkChars": 8,
    });
    json!({
        "providerId": "test-scripted",
        "modelId": "test-model",
        "limits": {"contextWindow": 131072, "maxOutputTokens": 8192},
        "turns": [turn, turn, turn],
    })
}

fn spawn_server(root: &Path, script: &Path, profile: &str) -> ServerProcess {
    let child = Command::new(binary())
        .arg("serve")
        .arg("--root")
        .arg(root.join("store"))
        .arg("--workspace")
        .arg(root.join("workspace"))
        .arg("--profile")
        .arg(profile)
        .arg("--script")
        .arg(script)
        .arg("--approval")
        .arg("allow")
        // "Every turn calls the slow tool" is only true with the test surface offered;
        // without it the probe is an unknown tool and the premise of these tests is gone
        // (H0-B14).
        .arg("--test-tools")
        .stdout(Stdio::null())
        .stderr(Stdio::from(
            std::fs::File::create(root.join("server.err")).expect("stderr"),
        ))
        .spawn()
        .expect("spawn pet-harness serve");
    ServerProcess { child }
}

fn server_stderr(root: &Path) -> String {
    std::fs::read_to_string(root.join("server.err")).unwrap_or_default()
}

fn profile_for(label: &str) -> String {
    format!(
        "profile:r2-multi-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    )
}

struct PipeClient {
    reader: BufReader<std::fs::File>,
    writer: std::fs::File,
    next_id: u64,
}

impl PipeClient {
    fn connect(pipe_name: &str) -> PipeClient {
        let deadline = Instant::now() + Duration::from_secs(20);
        loop {
            match std::fs::OpenOptions::new()
                .read(true)
                .write(true)
                .open(pipe_name)
            {
                Ok(file) => {
                    let reader = BufReader::new(file.try_clone().expect("clone"));
                    return PipeClient {
                        reader,
                        writer: file,
                        next_id: 1,
                    };
                }
                Err(_) if Instant::now() < deadline => {
                    std::thread::sleep(Duration::from_millis(25))
                }
                Err(error) => panic!("cannot connect to {pipe_name}: {error}"),
            }
        }
    }

    fn send(&mut self, frame: &Value) {
        let mut text = serde_json::to_vec(frame).expect("frame");
        text.push(b'\n');
        self.writer.write_all(&text).expect("write");
        self.writer.flush().expect("flush");
    }

    fn read_frame(&mut self) -> Option<Value> {
        let mut line = String::new();
        match self.reader.read_line(&mut line) {
            Ok(0) => None,
            Ok(_) => {
                let text = line.trim();
                if text.is_empty() {
                    return self.read_frame();
                }
                serde_json::from_str(text).ok()
            }
            Err(_) => None,
        }
    }

    fn call(&mut self, method: &str, params: Value) -> Value {
        let id = self.next_id;
        self.next_id += 1;
        self.send(&json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}));
        loop {
            match self.read_frame() {
                Some(frame) if frame.get("id") == Some(&json!(id)) => return frame,
                Some(_) => continue,
                None => panic!("connection closed while waiting for {method}"),
            }
        }
    }

    /// Reads until this connection's own `turn_terminal`, ignoring everything else.
    fn wait_for_terminal(&mut self, timeout: Duration) -> Option<Value> {
        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline {
            let frame = self.read_frame()?;
            if frame["method"] != "event" || frame["params"]["class"] != "durable" {
                continue;
            }
            let envelope = &frame["params"]["envelope"];
            if envelope["category"] == "turn_terminal" {
                return Some(envelope["payload"].clone());
            }
        }
        None
    }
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

struct Session {
    client: PipeClient,
    profile: String,
    instance: String,
    epoch: u64,
    session_id: String,
}

fn open_session(pipe_name: &str, profile: &str, session_id: &str, index: usize) -> Session {
    let mut client = PipeClient::connect(pipe_name);
    let hello = client.call("hello", hello_params());
    assert_eq!(hello["result"]["kind"], "hello", "client {index}: {hello}");
    let epoch = hello["result"]["instanceEpoch"].as_u64().expect("epoch");
    let instance = hello["result"]["instanceId"]
        .as_str()
        .expect("instance")
        .to_string();
    let attach = client.call(
        "session.attach",
        json!({
            "identity": identity(profile, &instance, epoch, session_id),
            "cursor": {"mode": "live_only", "instanceId": instance, "instanceEpoch": epoch, "sequence": 0},
            "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
        }),
    );
    assert_eq!(
        attach["result"]["kind"], "attach",
        "client {index}: {attach}"
    );
    let submit = client.call(
        "session.submit",
        json!({
            "identity": identity(profile, &instance, epoch, session_id),
            "submission": {
                "submissionId": format!("submission:multi-{index}"),
                "payload": {"text": format!("hold a tool open for client {index}")},
            },
        }),
    );
    assert_eq!(
        submit["result"]["receipt"]["status"], "accepted",
        "client {index}: {submit}"
    );
    Session {
        client,
        profile: profile.to_string(),
        instance,
        epoch,
        session_id: session_id.to_string(),
    }
}

#[test]
fn three_clients_attach_submit_cancel_and_one_disconnect_does_not_disturb_the_rest() {
    let root = temp_root("three");
    let script_path = root.join("script.json");
    std::fs::write(&script_path, slow_script().to_string()).expect("script");
    let profile = profile_for("three");
    let mut server = spawn_server(&root, &script_path, &profile);
    let pipe_name = pet_rpc::pipe_name_for(&profile);

    let sessions = ["session:multi-a", "session:multi-b", "session:multi-c"];
    let mut opened: Vec<Session> = sessions
        .iter()
        .enumerate()
        .map(|(index, session)| open_session(&pipe_name, &profile, session, index))
        .collect();

    // All three are attached at the same time; that is the property under test.
    assert_eq!(opened.len(), 3);

    // Let each turn reach the tool, then cancel all three.
    std::thread::sleep(Duration::from_millis(400));
    let mut turn_ids = Vec::new();
    for session in opened.iter_mut() {
        let cancel = session.client.call(
            "turn.cancel",
            json!({
                "identity": identity(&session.profile, &session.instance, session.epoch, &session.session_id),
                "reason": "user_stop",
            }),
        );
        assert_eq!(cancel["result"]["kind"], "cancel", "{cancel}");
        assert_eq!(cancel["result"]["cancelRequested"], true);
        assert_eq!(
            cancel["result"]["quiescent"], false,
            "an ack never claims quiescence"
        );
        turn_ids.push(
            cancel["result"]["turnId"]
                .as_str()
                .unwrap_or_default()
                .to_string(),
        );
    }

    // Client B drops its connection right after the ack. Its turn still settles on
    // the server; A and C must not notice.
    let dropped = opened.remove(1);
    let dropped_session = dropped.session_id.clone();
    drop(dropped);

    for session in opened.iter_mut() {
        let terminal = session.client.wait_for_terminal(Duration::from_secs(30));
        assert!(
            terminal.is_some(),
            "client on {} lost its terminal after another client disconnected",
            session.session_id
        );
        let terminal = terminal.expect("terminal");
        assert_eq!(terminal["terminalState"], "cancelled", "{terminal}");
        assert_eq!(
            terminal["finalizationAttempts"], 0,
            "a cancelled turn records no finalization"
        );
    }

    // The service is still the same process, still serving.
    assert!(
        server.child.try_wait().expect("poll").is_none(),
        "the server must survive a client disconnect; stderr:\n{}",
        server_stderr(&root)
    );
    let stderr = server_stderr(&root);
    assert!(
        !stderr.contains("os error 5"),
        "the service must not fail with ERROR_ACCESS_DENIED: {stderr}"
    );

    // The dropped client's turn is sealed too: the service did not leak it.
    let mut observer = PipeClient::connect(&pipe_name);
    let hello = observer.call("hello", hello_params());
    let epoch = hello["result"]["instanceEpoch"].as_u64().expect("epoch");
    let instance = hello["result"]["instanceId"]
        .as_str()
        .expect("instance")
        .to_string();
    let fetch = observer.call(
        "event.fetch",
        json!({
            "identity": identity(&profile, &instance, epoch, &dropped_session),
            "fromSequence": 1,
            "toSequence": null,
            "limitEvents": 100,
            "instance": {"instanceId": instance, "instanceEpoch": epoch},
        }),
    );
    let events = fetch["result"]["events"]
        .as_array()
        .expect("events")
        .clone();
    assert!(
        events.iter().any(|frame| {
            frame["envelope"]["category"] == "turn_terminal"
                && frame["envelope"]["payload"]["terminalState"] == "cancelled"
        }),
        "the disconnected client's turn must still be sealed: {fetch}"
    );

    let _ = turn_ids;
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_second_server_for_the_same_profile_is_refused_while_the_first_serves() {
    let root = temp_root("second-server");
    let script_path = root.join("script.json");
    std::fs::write(&script_path, slow_script().to_string()).expect("script");
    let profile = profile_for("second");
    let mut server = spawn_server(&root, &script_path, &profile);
    let pipe_name = pet_rpc::pipe_name_for(&profile);

    // The first server is up: a client can handshake.
    let mut client = PipeClient::connect(&pipe_name);
    assert_eq!(
        client.call("hello", hello_params())["result"]["kind"],
        "hello"
    );

    // A second server on the same profile must fail, and say why.
    let second = Command::new(binary())
        .arg("serve")
        .arg("--root")
        .arg(root.join("store"))
        .arg("--workspace")
        .arg(root.join("workspace"))
        .arg("--profile")
        .arg(&profile)
        .arg("--script")
        .arg(&script_path)
        .arg("--approval")
        .arg("allow")
        .output()
        .expect("run second server");
    assert!(
        !second.status.success(),
        "a second server must not start: {:?}",
        second.status
    );
    let text = format!(
        "{}{}",
        String::from_utf8_lossy(&second.stdout),
        String::from_utf8_lossy(&second.stderr)
    );
    assert!(
        text.contains("lease held"),
        "the same data root must be refused by the writer lease: {text}"
    );

    // The lease protects the *store*; the pipe name protects the *endpoint*. A
    // second server pointed at a different store root but the same profile has no
    // lease conflict and must still lose the name: unique creation is what makes
    // "one endpoint per profile" true.
    let other_root = root.join("other-store");
    std::fs::create_dir_all(&other_root).expect("other root");
    let second = Command::new(binary())
        .arg("serve")
        .arg("--root")
        .arg(&other_root)
        .arg("--workspace")
        .arg(root.join("workspace"))
        .arg("--profile")
        .arg(&profile)
        .arg("--script")
        .arg(&script_path)
        .arg("--approval")
        .arg("allow")
        .output()
        .expect("run second server on another root");
    assert!(
        !second.status.success(),
        "the endpoint name must not be taken over: {:?}",
        second.status
    );
    let text = format!(
        "{}{}",
        String::from_utf8_lossy(&second.stdout),
        String::from_utf8_lossy(&second.stderr)
    );
    assert!(
        text.contains("already owned by another process"),
        "the pipe refusal must name the reason: {text}"
    );

    // The first server still answers, and its endpoint is unchanged.
    assert_eq!(
        client.call("ping", json!({"nonce": "still-alive"}))["result"]["kind"],
        "ping"
    );
    assert!(server.child.try_wait().expect("poll").is_none());
    let _ = std::fs::remove_dir_all(&root);
}
