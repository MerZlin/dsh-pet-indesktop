//! V2 RPC `task.read` / `task.list` read the same visible branch history the model tools read.
//!
//! A cleared boundary, retention and an unpublished result all hide the eventized result from
//! the model's `task.read` / `task.list`. The RPC surface must answer from the same scoped
//! resolution — while keeping its parent-turn ownership check — so a stale SQL projection
//! cannot resurrect a result that current history no longer shows.

use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use pet_harness::tasks::{TaskControlBridge, TaskWiring};
use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::ports::{Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};
use pet_store::{schema, Store, TaskChildRow, TaskResultRow};
use pet_tools::tasks::{TaskControl, TaskList, TaskRead};

const PROFILE: &str = "profile:rpc-visibility";
const INSTANCE: &str = "instance:rpc-visibility";
const SESSION: &str = "session:rpc-visibility";
const BRANCH: &str = "branch:main";
const TURN: &str = "turn:rpc-visibility";
const TASK: &str = "task:9-0001";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-rpc-visibility-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn identity(branch: &str, turn: &str) -> Identity {
    Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        SESSION,
        branch,
    )
    .with_turn(turn)
}

fn tool_context(branch: &str, turn: &str) -> ToolContext {
    ToolContext {
        identity: identity(branch, turn).with_operation("operation:rpc-visibility"),
        workspace_root: PathBuf::from("."),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

fn result_row(revision: u64, summary: &str, recorded_at: &str) -> TaskResultRow {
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
        requests_used: revision,
        recorded_at: recorded_at.to_string(),
        consumed_at: None,
        merge_committed_at: None,
        merge_claim_at: None,
    }
}

struct Fixture {
    root: PathBuf,
    harness: Arc<Harness>,
    client: Client,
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
        self.send(&json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}))
            .await;
        let deadline = Instant::now() + Duration::from_secs(15);
        while Instant::now() < deadline {
            let Some(frame) = self.read_frame().await else {
                panic!("the server closed before answering {method}");
            };
            if frame.get("id") == Some(&json!(id)) {
                return frame;
            }
        }
        panic!("no answer to {method}");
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

impl Fixture {
    async fn start(label: &str, retention_seconds: u64) -> Fixture {
        let root = temp_root(label);
        let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
        config.profile_id = PROFILE.to_string();
        config.instance_id = INSTANCE.to_string();
        config.instance_epoch = 1;
        config.limits.retention_seconds = retention_seconds;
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
        Fixture {
            root,
            harness,
            client,
        }
    }

    fn store(&self) -> &Store {
        self.harness.store()
    }

    fn seed(&self, result_recorded_at: &str) {
        let store = self.store();
        store
            .record_turn_start(&identity(BRANCH, TURN), TURN, None)
            .expect("turn start");
        store
            .task_record_spawn(TaskChildRow {
                task_id: TASK.to_string(),
                parent_turn_id: TURN.to_string(),
                parent_session_id: SESSION.to_string(),
                child_session_id: format!("session:child:{TASK}"),
                workspace_mode: "read_only".to_string(),
                allowed_paths: Vec::new(),
                reserved_requests: 3,
                state: "settled".to_string(),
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
                detached: true,
                wall_clock_ms: None,
                tool_time_ms: None,
                origin: Some("model_task_spawn".to_string()),
            })
            .expect("child row");
        store
            .task_record_result(result_row(1, "VISIBLE-RESULT", result_recorded_at))
            .expect("result row");
    }

    async fn rpc_read(&mut self) -> Value {
        self.client
            .call(
                "task.read",
                json!({"identity": identity(BRANCH, TURN).to_value(), "taskId": TASK}),
            )
            .await
    }

    async fn rpc_list(&mut self) -> Value {
        self.client
            .call(
                "task.list",
                json!({"identity": identity(BRANCH, TURN).to_value()}),
            )
            .await
    }

    async fn model_read(&self) -> Option<Value> {
        let bridge = Arc::new(TaskControlBridge::new(
            self.harness.tasks(),
            TaskWiring::default(),
        ));
        let control: Arc<dyn TaskControl> = bridge;
        let tool = TaskRead::new(control);
        let ctx = tool_context(BRANCH, "turn:next");
        let prepared = tool
            .prepare(&json!({"taskId": TASK}), &ctx)
            .expect("prepare");
        let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
        execution
            .output
            .as_deref()
            .and_then(|bytes| serde_json::from_slice::<Value>(bytes).ok())
    }

    async fn model_list(&self) -> Value {
        let bridge = Arc::new(TaskControlBridge::new(
            self.harness.tasks(),
            TaskWiring::default(),
        ));
        let control: Arc<dyn TaskControl> = bridge;
        let tool = TaskList::new(control);
        let ctx = tool_context(BRANCH, TURN);
        let prepared = tool.prepare(&json!({}), &ctx).expect("prepare");
        let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
        serde_json::from_slice(&execution.output.expect("list answer")).expect("list json")
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn clear_hides_the_result_from_rpc_and_model_reads() {
    let mut fixture = Fixture::start("clear", 604_800).await;
    fixture.seed("2026-12-21T00:01:00.000Z");

    let rpc = fixture.rpc_read().await;
    assert_eq!(
        rpc["result"]["result"]["summary"], "VISIBLE-RESULT",
        "{rpc}"
    );
    let list = fixture.rpc_list().await;
    assert_eq!(
        list["result"]["children"][0]["result"]["summary"], "VISIBLE-RESULT",
        "{list}"
    );
    assert_eq!(
        fixture.model_read().await.expect("model read")["summary"],
        "VISIBLE-RESULT"
    );
    assert_eq!(
        fixture.model_list().await["children"][0]["result"]["summary"],
        "VISIBLE-RESULT"
    );

    fixture
        .store()
        .invalidate_history_memory(&identity(BRANCH, TURN), "clear")
        .expect("clear boundary");

    let rpc = fixture.rpc_read().await;
    assert!(
        rpc.get("error").is_some(),
        "RPC task.read must not resurrect a cleared result: {rpc}"
    );
    let list = fixture.rpc_list().await;
    assert!(
        list["result"]["children"][0]["result"].is_null(),
        "RPC task.list must not show a cleared result: {list}"
    );
    assert!(
        !list.to_string().contains("VISIBLE-RESULT"),
        "no stale summary reaches the wire: {list}"
    );
    assert!(
        fixture.model_read().await.is_none(),
        "model task.read hides the cleared result"
    );
    let model_list = fixture.model_list().await;
    assert!(
        model_list["children"][0]["result"].is_null(),
        "model task.list hides the cleared result: {model_list}"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn retention_hides_the_result_from_rpc_and_model_reads() {
    let mut fixture = Fixture::start("retention", 1).await;
    fixture.seed("2020-01-01T00:00:00.000Z");
    fixture
        .store()
        .task_accept_result_in_scope(SESSION, BRANCH, TURN, TASK, 1, "2026-12-21T00:02:00.000Z")
        .expect("consume the result");
    fixture
        .store()
        .record_turn_terminal(TURN, "completed", "event:turn-terminal")
        .expect("turn terminal");
    fixture.store().prune().expect("retention pass");
    assert!(
        fixture
            .store()
            .task_results_in_scope(SESSION, BRANCH)
            .expect("scoped results")
            .is_empty(),
        "the retention pass really hid the result from the visible lineage"
    );

    let rpc = fixture.rpc_read().await;
    assert!(
        rpc.get("error").is_some(),
        "RPC task.read must not resurrect a retained-away result: {rpc}"
    );
    let list = fixture.rpc_list().await;
    assert!(
        !list.to_string().contains("VISIBLE-RESULT"),
        "RPC task.list must not show a retained-away result: {list}"
    );
    assert!(list["result"]["children"][0]["result"].is_null(), "{list}");
    assert!(
        fixture.model_read().await.is_none(),
        "model task.read hides the retained-away result"
    );
    assert!(
        !fixture
            .model_list()
            .await
            .to_string()
            .contains("VISIBLE-RESULT"),
        "model task.list hides the retained-away result"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_unpublished_result_revision_is_not_readable_over_rpc_or_model_tools() {
    let mut fixture = Fixture::start("unpublished", 604_800).await;
    fixture.seed("2026-12-21T00:01:00.000Z");
    fixture
        .store()
        .task_record_result(result_row(
            2,
            "UNPUBLISHED-RESULT",
            "2026-12-21T00:02:00.000Z",
        ))
        .expect("second result");
    // Leave the revision-2 lane row durable but unpublished, as a refused/interrupted
    // publish leaves it.
    let database = schema::db_path(&fixture.root.join("store"));
    let connection = rusqlite::Connection::open(&database).expect("open store");
    let changed = connection
        .execute(
            "UPDATE events SET published_at = NULL \
             WHERE session_id = ?1 AND branch_id = ?2 AND category = 'branch' \
               AND json_extract(envelope, '$.payload.taskId') = ?3 \
               AND json_extract(envelope, '$.payload.resultRevision') = 2",
            rusqlite::params![SESSION, BRANCH, TASK],
        )
        .expect("unpublish revision two");
    assert_eq!(changed, 1, "one revision-2 lane event");

    let rpc = fixture.rpc_read().await;
    assert_eq!(
        rpc["result"]["result"]["summary"], "VISIBLE-RESULT",
        "the newest *published* revision is what current history shows: {rpc}"
    );
    assert_eq!(rpc["result"]["result"]["resultRevision"], 1, "{rpc}");
    let list = fixture.rpc_list().await;
    assert_eq!(
        list["result"]["children"][0]["result"]["resultRevision"], 1,
        "{list}"
    );
    assert!(
        !list.to_string().contains("UNPUBLISHED-RESULT"),
        "an unpublished revision never reaches list: {list}"
    );
    let model = fixture.model_read().await.expect("model read");
    assert_eq!(model["summary"], "VISIBLE-RESULT", "{model}");
    assert_eq!(model["resultRevision"], 1, "{model}");
    let model_list = fixture.model_list().await;
    assert_eq!(
        model_list["children"][0]["result"]["resultRevision"], 1,
        "{model_list}"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rpc_owner_checks_still_hold_over_the_scoped_read() {
    let mut fixture = Fixture::start("owner", 604_800).await;
    fixture.seed("2026-12-21T00:01:00.000Z");
    let refused = fixture
        .client
        .call(
            "task.read",
            json!({
                "identity": Identity::new(
                    PROFILE,
                    INSTANCE,
                    1,
                    "backend:harness",
                    "session:not-the-parent",
                    BRANCH,
                )
                .with_turn(TURN)
                .to_value(),
                "taskId": TASK
            }),
        )
        .await;
    assert_eq!(refused["error"]["code"], -32042, "{refused}");
    assert_eq!(refused["error"]["data"]["reason"], "not_your_child");
    let list = fixture
        .client
        .call(
            "task.list",
            json!({
                "identity": Identity::new(
                    PROFILE,
                    INSTANCE,
                    1,
                    "backend:harness",
                    "session:not-the-parent",
                    BRANCH,
                )
                .with_turn(TURN)
                .to_value()
            }),
        )
        .await;
    assert_eq!(list["error"]["code"], -32042, "{list}");
    assert_eq!(list["error"]["data"]["reason"], "not_your_child");
}
