//! F12: when a real parent turn and its real child turn are killed and reopened, the recovered
//! child Delivery/Terminal events belong to the child's history domain (`backend:child`) while
//! naming the restarted instance's id/epoch. The parent task result lane keeps the parent domain
//! and the restarted epoch.

#![cfg(windows)]

use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};

use pet_harness::{Harness, HarnessConfig};
use pet_kernel::event::Category;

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
        "pet-child-recovery-backend-{label}-{}-{}",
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

fn hello_params() -> Value {
    json!({
        "protocolVersion": "ipc/1",
        "minProtocolVersion": "ipc/1",
        "clientKind": "test",
        "clientVersion": "1",
        "features": [],
        "transport": "windows-named-pipe",
    })
}

struct PipeClient {
    reader: BufReader<tokio::io::ReadHalf<tokio::net::windows::named_pipe::NamedPipeClient>>,
    writer: tokio::io::WriteHalf<tokio::net::windows::named_pipe::NamedPipeClient>,
    next_id: u64,
}

impl PipeClient {
    async fn connect(pipe_name: &str) -> std::io::Result<PipeClient> {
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

    async fn call(&mut self, method: &str, params: Value) -> Value {
        let id = self.next_id;
        self.next_id += 1;
        let mut text = serde_json::to_vec(&json!({
            "jsonrpc": "2.0",
            "id": id,
            "method": method,
            "params": params,
        }))
        .expect("frame");
        text.push(b'\n');
        self.writer.write_all(&text).await.expect("write");
        self.writer.flush().await.expect("flush");
        let deadline = Instant::now() + Duration::from_secs(30);
        loop {
            let mut line = String::new();
            match tokio::time::timeout(Duration::from_secs(20), self.reader.read_line(&mut line))
                .await
            {
                Ok(Ok(0)) | Ok(Err(_)) | Err(_) => {
                    panic!("connection closed while waiting for response to {method}")
                }
                Ok(Ok(_)) => {}
            }
            let text = line.trim();
            if text.is_empty() {
                continue;
            }
            if let Ok(frame) = serde_json::from_str::<Value>(text) {
                if frame.get("id") == Some(&json!(id)) {
                    return frame;
                }
            }
            assert!(Instant::now() < deadline, "timed out waiting for {method}");
        }
    }
}

fn child_started(store_root: &Path, parent_session: &str) -> Option<(String, String, String)> {
    let path = pet_store::schema::db_path(store_root);
    let raw = rusqlite::Connection::open_with_flags(
        &path,
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY | rusqlite::OpenFlags::SQLITE_OPEN_URI,
    )
    .ok()?;
    raw.busy_timeout(Duration::from_millis(100)).ok()?;
    let row: Option<(String, String, String)> = raw
        .query_row(
            "SELECT json_extract(e.envelope, '$.identity.turnId'), \
                    json_extract(e.envelope, '$.identity.sessionId'), \
                    json_extract(e.envelope, '$.identity.branchId') \
             FROM events e \
             WHERE e.category = 'user_intent' \
               AND json_extract(e.envelope, '$.identity.backendId') = 'backend:child' \
               AND json_extract(e.envelope, '$.identity.sessionId') != ?1 \
             ORDER BY e.row_id DESC LIMIT 1",
            [parent_session],
            |row| {
                Ok((
                    row.get::<_, Option<String>>(0)?,
                    row.get::<_, Option<String>>(1)?,
                    row.get::<_, Option<String>>(2)?,
                ))
            },
        )
        .ok()
        .and_then(|(turn, session, branch)| Some((turn?, session?, branch?)));
    row
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_killed_parent_and_child_recover_in_their_own_history_domains() {
    let root = temp_root("kill");
    let script = pet_providers::Script::new(vec![
        pet_providers::ScriptedTurn::tool_use(vec![pet_providers::ScriptedToolCall {
            name: "task.spawn".to_string(),
            arguments: json!({
                "task": "hold the child turn open",
                "workspaceMode": "read_only",
                "budget": {"modelRequests": 4}
            }),
            delay_ms: None,
        }]),
        pet_providers::ScriptedTurn::tool_use(vec![pet_providers::ScriptedToolCall {
            name: "test.sleep".to_string(),
            arguments: json!({"ms": 60_000}),
            delay_ms: None,
        }]),
        pet_providers::ScriptedTurn::tool_use(vec![pet_providers::ScriptedToolCall {
            name: "test.sleep".to_string(),
            arguments: json!({"ms": 60_000}),
            delay_ms: None,
        }]),
    ]);
    let script_path = root.join("script.json");
    std::fs::write(&script_path, script.to_json()).expect("script");
    let profile = profile_for(&root);
    let parent_session = "session:recovery-parent";
    let parent_branch = "branch:main";
    let stderr = std::fs::File::create(root.join("server.err")).expect("stderr file");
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
        .stderr(Stdio::from(stderr))
        .spawn()
        .expect("spawn pet-harness");
    let mut server = ServerProcess { child };
    let pipe_name = pet_rpc::pipe_name_for(&profile, &root.join("store"));
    let mut client = PipeClient::connect(&pipe_name).await.expect("connect");
    let hello = client.call("hello", hello_params()).await;
    assert_eq!(hello["result"]["kind"], "hello", "{hello}");
    let old_epoch = hello["result"]["instanceEpoch"].as_u64().expect("epoch");
    let old_instance = hello["result"]["instanceId"]
        .as_str()
        .expect("instance")
        .to_string();
    let scope = json!({
        "profileId": profile,
        "instanceId": old_instance,
        "instanceEpoch": old_epoch,
        "backendId": "backend:local-harness",
        "sessionId": parent_session,
        "branchId": parent_branch,
    });
    let submit = client
        .call(
            "session.submit",
            json!({
                "identity": scope,
                "submission": {
                    "submissionId": "submission:recovery-parent",
                    "payload": {"text": "delegate work to a child"},
                },
            }),
        )
        .await;
    assert!(submit.get("error").is_none(), "{submit}");
    let parent_turn = submit["result"]["receipt"]["turnId"]
        .as_str()
        .expect("parent turn id")
        .to_string();

    let deadline = Instant::now() + Duration::from_secs(30);
    let mut child_scope = None;
    while Instant::now() < deadline && child_scope.is_none() {
        child_scope = child_started(&root.join("store"), parent_session);
        if child_scope.is_none() {
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
    }
    let (child_turn, child_session, child_branch) =
        child_scope.expect("the real child turn wrote its user intent before the kill");

    let _ = server.child.kill();
    let _ = server.child.wait();
    drop(client);
    drop(server);

    let reopened = {
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
            config.profile_id = profile.clone();
            match Harness::open(config) {
                Ok(harness) => break std::sync::Arc::new(harness),
                Err(error) if Instant::now() < deadline => {
                    let _ = error;
                    std::thread::sleep(Duration::from_millis(50));
                }
                Err(error) => panic!("reopening the killed store failed: {error}"),
            }
        }
    };
    let restart_identity = reopened.instance_identity();
    let new_epoch = reopened.store().instance_epoch();
    assert!(
        new_epoch > old_epoch,
        "{new_epoch} must move past {old_epoch}"
    );
    assert_ne!(restart_identity.instance_id, old_instance);

    let store = reopened.store();
    let child_events = store
        .read_all_events(&child_session, &child_branch)
        .expect("child events");
    let recovered: Vec<_> = child_events
        .iter()
        .filter(|event| {
            event.identity.turn_id.as_deref() == Some(child_turn.as_str())
                && matches!(event.category, Category::Delivery | Category::TurnTerminal)
        })
        .collect();
    assert!(
        recovered
            .iter()
            .any(|event| event.category == Category::Delivery),
        "the child turn has a recovered Delivery: {recovered:?}"
    );
    assert!(
        recovered
            .iter()
            .any(|event| event.category == Category::TurnTerminal),
        "the child turn has a recovered Terminal: {recovered:?}"
    );
    for event in &recovered {
        assert_eq!(
            event.identity.backend_id, "backend:child",
            "recovered child history stays in the child domain: {:?}",
            event.identity
        );
        assert_eq!(event.identity.session_id, child_session);
        assert_eq!(event.identity.branch_id, child_branch);
        assert_eq!(event.identity.instance_id, restart_identity.instance_id);
        assert_eq!(event.identity.instance_epoch, new_epoch);
    }
    assert!(
        store
            .turn(&child_turn)
            .expect("child turn read")
            .expect("child turn row")
            .terminal_state
            .as_deref()
            .is_some(),
        "the recovered child turn is terminal"
    );

    let children = store.task_children(&parent_turn).expect("children");
    assert_eq!(children.len(), 1, "{children:?}");
    let task = &children[0];
    assert_eq!(task.child_session_id, child_session);
    let parent_events = store
        .read_all_events(parent_session, parent_branch)
        .expect("parent events");
    let results: Vec<_> = parent_events
        .iter()
        .filter(|event| {
            event.category == Category::Branch
                && event.payload["kind"] == "task_result"
                && event.payload["taskId"] == task.task_id.as_str()
        })
        .collect();
    assert_eq!(results.len(), 1, "one parent task result: {results:?}");
    let result = results[0];
    assert_eq!(
        result.identity.backend_id, "backend:local-harness",
        "the parent task result stays in the parent domain: {:?}",
        result.identity
    );
    assert_eq!(result.identity.session_id, parent_session);
    assert_eq!(result.identity.branch_id, parent_branch);
    assert_eq!(result.identity.instance_epoch, new_epoch);
    assert_eq!(result.identity.instance_id, format!("instance:{new_epoch}"));
    drop(reopened);
    let _ = std::fs::remove_dir_all(&root);
}
