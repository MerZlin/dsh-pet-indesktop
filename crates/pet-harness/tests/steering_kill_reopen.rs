//! A real process kill between the steering RPC acceptance and the first flush must not
//! lose the accepted text.
//!
//! The test drives the public JSON-RPC surface over the harness named pipe, waits for a
//! long-running tool so the steering submission is accepted while the turn is busy, kills
//! the process immediately after the submit returns, then reopens the store and recovers.
//! The accepted text must be in the branch as a deferred steering intent, with its durable
//! receipt and a terminal that names it.

#![cfg(windows)]

use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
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

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-harness-steer-kill-{label}-{}-{}",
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

fn identity(profile: &str, instance: &str, epoch: u64) -> Value {
    json!({
        "profileId": profile,
        "instanceId": instance,
        "instanceEpoch": epoch,
        "backendId": "backend:local-harness",
        "sessionId": "session:steer-kill",
        "branchId": "branch:main",
    })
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

mod pipe {
    use super::*;
    use std::time::Instant;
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
                    Ok(Ok(0)) | Ok(Err(_)) | Err(_) => return None,
                    Ok(Ok(_)) => {
                        let text = line.trim();
                        if text.is_empty() {
                            continue;
                        }
                        return serde_json::from_str(text).ok();
                    }
                }
            }
        }

        pub async fn call(&mut self, method: &str, params: Value) -> Value {
            let id = self.next_id;
            self.next_id += 1;
            self.send(&json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}))
                .await;
            let deadline = Instant::now() + Duration::from_secs(30);
            loop {
                let Some(frame) = self.read_frame().await else {
                    panic!("connection closed while waiting for response to {method}");
                };
                if frame.get("id") == Some(&json!(id)) {
                    return frame;
                }
                if Instant::now() > deadline {
                    panic!("timed out waiting for response to {method}");
                }
            }
        }
    }
}

fn open_store(root: &Path, profile: &str) -> pet_store::Store {
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        match pet_store::Store::open(pet_store::StoreOptions::new(
            root.join("store"),
            profile,
            "instance:restart",
            2,
        )) {
            Ok(store) => return store,
            Err(error) if Instant::now() < deadline => {
                let _ = error;
                std::thread::sleep(Duration::from_millis(50));
            }
            Err(error) => panic!("reopening the killed store failed: {error}"),
        }
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_kill_after_steering_accept_before_flush_keeps_the_text_for_recovery() {
    use pipe::PipeClient;

    let root = temp_root("accept-window");
    let script = pet_providers::Script::new(vec![
        pet_providers::ScriptedTurn::tool_use(vec![pet_providers::ScriptedToolCall {
            name: "test.sleep".to_string(),
            arguments: json!({"ms": 8000}),
            delay_ms: None,
        }]),
        pet_providers::ScriptedTurn::text("must not be reached before the kill"),
    ]);
    let script_path = root.join("script.json");
    std::fs::write(&script_path, script.to_json()).expect("script");
    let profile = profile_for(&root);
    let child = Command::new(binary())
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
        .arg("--test-tools")
        .stdout(Stdio::null())
        .stderr(Stdio::from(
            std::fs::File::create(root.join("server.err")).expect("stderr file"),
        ))
        .spawn()
        .expect("spawn pet-harness");
    let mut server = ServerProcess { child };
    let pipe_name = pet_rpc::pipe_name_for(&profile, &root.join("store"));
    let mut client = PipeClient::connect(&pipe_name).await.expect("connect");
    let hello = client.call("hello", hello_params()).await;
    let epoch = hello["result"]["instanceEpoch"].as_u64().expect("epoch");
    let instance = hello["result"]["instanceId"]
        .as_str()
        .expect("instance")
        .to_string();
    let scope = identity(&profile, &instance, epoch);
    client
        .call(
            "session.attach",
            json!({
                "identity": scope,
                "cursor": {"mode": "live_only", "instanceId": instance, "instanceEpoch": epoch, "sequence": 0},
                "subscription": {"wantDisplay": false, "streams": [], "wantDiagnostics": false},
            }),
        )
        .await;
    let submit = client
        .call(
            "session.submit",
            json!({
                "identity": scope,
                "submission": {"submissionId": "submission:kill-task", "payload": {"text": "run a long tool"}},
            }),
        )
        .await;
    assert_eq!(
        submit["result"]["receipt"]["status"], "accepted",
        "{submit}"
    );

    // Wait for a durable tool started transition so the turn's first round has already
    // passed steering admission and is now busy in the tool.
    let deadline = Instant::now() + Duration::from_secs(20);
    let mut started = false;
    while Instant::now() < deadline && !started {
        let Some(frame) = client.read_frame().await else {
            break;
        };
        if frame["method"] == "event"
            && frame["params"]["class"] == "durable"
            && frame["params"]["envelope"]["category"] == "operation_transition"
            && frame["params"]["envelope"]["payload"]["toState"] == "started"
        {
            started = true;
        }
    }
    assert!(started, "the tool must have started before steering");

    let steering_text = "keep this steering across the kill";
    let steering = client
        .call(
            "session.submit",
            json!({
                "identity": scope,
                "submission": {
                    "submissionId": "submission:kill-steer",
                    "payload": {"text": steering_text, "intentKind": "steering"},
                },
            }),
        )
        .await;
    assert_eq!(
        steering["result"]["receipt"]["status"], "accepted",
        "{steering}"
    );

    // Kill immediately after the steering RPC returned success: the queue accepted the
    // steering but no round has flushed it to the branch log yet.
    let _ = server.child.kill();
    let _ = server.child.wait();
    drop(client);
    drop(server);

    let store = open_store(&root, &profile);
    let restarted_identity = pet_kernel::Identity::new(
        &profile,
        "instance:restart",
        store.instance_epoch(),
        "backend:local-harness",
        "session:steer-kill",
        "branch:main",
    );
    let outcome = pet_loop::recover(&store, &restarted_identity).expect("recover");
    assert_eq!(outcome.settled.len(), 1, "{outcome:?}");
    let events = store
        .read_all_events("session:steer-kill", "branch:main")
        .expect("events");
    let steering_event = events
        .iter()
        .find(|event| {
            event.category == pet_kernel::event::Category::UserIntent
                && event.payload["submissionId"] == "submission:kill-steer"
                && event.payload["intentKind"] == "steering"
        })
        .unwrap_or_else(|| {
            panic!(
                "the accepted steering text must enter the branch on recovery: {:?}",
                events
                    .iter()
                    .map(|event| (&event.category, &event.payload))
                    .collect::<Vec<_>>()
            )
        });
    let digest = steering_event.payload["contentRef"]["digest"]
        .as_str()
        .expect("content ref");
    assert_eq!(
        store.get_blob(digest).expect("blob"),
        steering_text.as_bytes()
    );
    let receipt_states: Vec<&str> = events
        .iter()
        .filter(|event| event.category == pet_kernel::event::Category::SteeringReceipt)
        .map(|event| event.payload["status"].as_str().expect("status"))
        .collect();
    assert_eq!(receipt_states, ["accepted", "deferred"]);
    let terminal = store
        .durable_turn_terminal("session:steer-kill", "branch:main", "turn:kill-task")
        .expect("read terminal");
    // The turn id is minted by start_turn from the submission suffix; find the terminal
    // of the killed task even if its counter suffix differs.
    let terminal = terminal.or_else(|| {
        events
            .iter()
            .find(|event| event.category == pet_kernel::event::Category::TurnTerminal)
            .cloned()
    });
    let terminal = terminal.expect("the killed turn has a terminal after recovery");
    let pending: Vec<&str> = terminal.payload["pendingItems"]
        .as_array()
        .map(|items| {
            items
                .iter()
                .filter_map(|item| item.as_str())
                .collect::<Vec<_>>()
        })
        .unwrap_or_default();
    assert!(
        pending
            .iter()
            .any(|item| item.contains("submission:kill-steer")),
        "the terminal names the steering it kept: {pending:?}"
    );
    let dedup = pet_kernel::DedupKey::from_identity(
        &restarted_identity.with_turn("turn:unused"),
        "submission:kill-steer",
    );
    let row = store
        .pending_steering(&dedup)
        .expect("pending row")
        .expect("pending row exists");
    assert_eq!(row.state, pet_store::PENDING_STEERING_DEFERRED);
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}
