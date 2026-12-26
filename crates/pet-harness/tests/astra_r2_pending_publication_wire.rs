//! Round-2 regression: a contemporary terminal row whose result lane is unpublished projects
//! `pending_publication` in the store, but the old IPC phase enum has no such member. The RPC
//! answer must stay schema-valid and never put that internal state on the wire.

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::Identity;
use pet_store::{Store, TaskChildRow, TaskResultRow};

const PROFILE: &str = "profile:astra-v5";
const INSTANCE: &str = "instance:astra-v5";
const SESSION: &str = "session:parent";
const BRANCH: &str = "branch:main";
const TURN: &str = "turn:parent";
const TASK: &str = "task:9-0001";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-astra-v5-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn identity() -> Identity {
    Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn(TURN)
}

struct Client {
    stream: tokio::io::DuplexStream,
    buffer: Vec<u8>,
    next_id: u64,
}

impl Client {
    fn new(stream: tokio::io::DuplexStream) -> Client {
        Client {
            stream,
            buffer: Vec::new(),
            next_id: 1,
        }
    }

    async fn send(&mut self, frame: &Value) {
        let mut text = serde_json::to_vec(frame).expect("frame");
        text.push(b'\n');
        self.stream.write_all(&text).await.expect("write frame");
        self.stream.flush().await.expect("flush");
    }

    async fn read_frame(&mut self) -> Option<Value> {
        loop {
            if let Some(position) = self.buffer.iter().position(|byte| *byte == b'\n') {
                let line: Vec<u8> = self.buffer.drain(..=position).collect();
                let text = String::from_utf8_lossy(&line[..line.len() - 1]).to_string();
                if text.trim().is_empty() {
                    continue;
                }
                return serde_json::from_str(&text).ok();
            }
            let mut chunk = [0u8; 8192];
            match tokio::time::timeout(Duration::from_secs(5), self.stream.read(&mut chunk)).await {
                Ok(Ok(0)) => return None,
                Ok(Ok(read)) => self.buffer.extend_from_slice(&chunk[..read]),
                Ok(Err(_)) => return None,
                Err(_) => return None,
            }
        }
    }

    async fn call(&mut self, method: &str, params: Value) -> Value {
        let id = self.next_id;
        self.next_id += 1;
        self.send(&json!({
            "jsonrpc": "2.0",
            "id": id,
            "method": method,
            "params": params,
        }))
        .await;
        loop {
            let frame = self.read_frame().await.expect("response frame");
            if frame.get("id").and_then(Value::as_u64) == Some(id) {
                return frame;
            }
        }
    }

    async fn hello(&mut self) {
        let answer = self
            .call(
                "hello",
                json!({
                    "protocolVersion": "ipc/1",
                    "minProtocolVersion": "ipc/1",
                    "clientKind": "test",
                    "clientVersion": "1",
                    "features": [],
                    "transport": "windows-named-pipe",
                }),
            )
            .await;
        assert_eq!(answer["result"]["kind"], "hello", "{answer}");
    }
}

fn trigger_name(task_id: &str) -> String {
    format!("refuse_result_publish_{}", task_id.replace([':', '-'], "_"))
}

fn refuse_result_publish(root: &Path, task_id: &str) -> rusqlite::Connection {
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
        .expect("raw connection");
    raw.execute_batch(&format!(
        "CREATE TRIGGER {} BEFORE UPDATE OF published_at ON events \
         WHEN OLD.published_at IS NULL AND NEW.published_at IS NOT NULL \
           AND json_extract(NEW.envelope, '$.payload.kind') = 'task_result' \
           AND json_extract(NEW.envelope, '$.payload.taskId') = '{task_id}' \
         BEGIN SELECT RAISE(ABORT, 'result publish refused'); END;",
        trigger_name(task_id)
    ))
    .expect("trigger installed");
    raw
}

fn result_row(revision: u64, summary: &str) -> TaskResultRow {
    TaskResultRow {
        task_id: TASK.to_string(),
        parent_turn_id: TURN.to_string(),
        result_revision: revision,
        kind: "committed".to_string(),
        summary: summary.to_string(),
        result_ref: format!("task-result://{TASK}/{revision}"),
        artifact_refs: "[]".to_string(),
        verification_state: "unverified".to_string(),
        base_digest: String::new(),
        changed_paths: "[]".to_string(),
        requests_used: 1,
        recorded_at: "2026-12-21T00:01:00.000Z".to_string(),
        consumed_at: None,
        merge_committed_at: None,
        merge_claim_at: None,
    }
}

fn schema_def_validator(definition: &str) -> jsonschema::Validator {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(|path| path.parent())
        .expect("workspace root")
        .join("contracts")
        .join("ipc.schema.json");
    let schema: Value =
        serde_json::from_str(&std::fs::read_to_string(&path).expect("ipc schema")).expect("json");
    let defs = schema["$defs"].clone();
    jsonschema::validator_for(&json!({
        "$ref": format!("#/$defs/{definition}"),
        "$defs": defs,
    }))
    .expect("schema compiles")
}

fn assert_valid(validator: &jsonschema::Validator, instance: &Value, what: &str) {
    let errors: Vec<String> = validator
        .iter_errors(instance)
        .map(|error| format!("{} at {}", error, error.instance_path))
        .collect();
    assert!(
        errors.is_empty(),
        "{what} is not schema-valid:\n{}\ninstance: {}",
        errors.join("\n"),
        serde_json::to_string_pretty(instance).unwrap_or_default()
    );
}

async fn start_fixture(label: &str) -> (PathBuf, Store, Client) {
    let root = temp_root(label);
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = PROFILE.to_string();
    config.instance_id = INSTANCE.to_string();
    config.instance_epoch = 1;
    let harness = Arc::new(
        Harness::open(config)
            .expect("harness opens")
            .with_workflow(ApprovalPolicy::Allow),
    );
    let server = harness.server();
    let (server_side, client_side) = tokio::io::duplex(256 * 1024);
    tokio::spawn(async move {
        let _ = pet_rpc::serve_stream(server, server_side).await;
    });
    let mut client = Client::new(client_side);
    client.hello().await;
    let store = harness.store().clone();
    (root, store, client)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn pending_publication_row_stays_schema_valid_on_real_rpc() {
    let (root, store, mut client) = start_fixture("wire").await;
    store
        .record_turn_start(&identity(), TURN, None)
        .expect("turn start");
    let child_session = pet_harness::tasks::model::namespaced_child_id("session", SESSION, TASK);
    store
        .task_record_spawn(TaskChildRow {
            task_id: TASK.to_string(),
            parent_turn_id: TURN.to_string(),
            parent_session_id: SESSION.to_string(),
            child_session_id: child_session,
            workspace_mode: "read_only".to_string(),
            allowed_paths: Vec::new(),
            reserved_requests: 3,
            state: "running".to_string(),
            created_at: "2026-12-21T00:00:00.000Z".to_string(),
            updated_at: "2026-12-21T00:00:00.000Z".to_string(),
            role_id: None,
            role_name: None,
            role_kind: None,
            role_model_connection_id: None,
            role_model_id: None,
            model_provider: None,
            model_connection_id: None,
            model_id: None,
            model_protocol: None,
            config_revision: None,
            brief: None,
            exec_snapshot: None,
            detached: false,
            wall_clock_ms: None,
            tool_time_ms: None,
            origin: Some("model_task_spawn".to_string()),
        })
        .expect("child row");
    let raw = refuse_result_publish(&root, TASK);
    let committed = store.task_settle_run(
        TASK,
        1,
        "settled",
        result_row(1, "unpublished result"),
        "2026-12-21T00:01:00.000Z",
    );
    assert!(
        committed.is_err(),
        "the publish trigger refused the lane update"
    );
    drop(raw);
    let rows = store.task_children(TURN).expect("children");
    assert_eq!(
        rows[0].state, "pending_publication",
        "the contemporary projection marks the terminal unpublished row"
    );

    let list = client
        .call("task.list", json!({"identity": identity().to_value()}))
        .await;
    assert!(list.get("error").is_none(), "{list}");
    let list_result = &list["result"];
    assert_eq!(list_result["kind"], "taskList", "{list}");
    assert_eq!(
        list_result["children"][0]["phase"], "running",
        "the unpublished terminal child maps to an existing non-terminal phase: {list}"
    );
    assert!(
        list_result["children"][0]["result"].is_null(),
        "no unpublished result leaks on the list: {list}"
    );
    assert!(
        !list.to_string().contains("pending_publication"),
        "the internal pending_publication state never reaches the wire: {list}"
    );
    let list_validator = schema_def_validator("taskListResult");
    assert_valid(&list_validator, list_result, "task.list result");

    let read = client
        .call(
            "task.read",
            json!({"identity": identity().to_value(), "taskId": TASK}),
        )
        .await;
    assert!(read.get("error").is_none(), "{read}");
    let read_result = &read["result"];
    assert_eq!(read_result["phase"], "running", "{read}");
    assert!(read_result["result"].is_null(), "{read}");
    assert!(!read.to_string().contains("pending_publication"), "{read}");
    let read_validator = schema_def_validator("taskReadResult");
    assert_valid(&read_validator, read_result, "task.read result");

    let _ = std::fs::remove_dir_all(&root);
}
