//! `task.list` over an in-memory stream pair: the protocol layer's own rules.
//!
//! The question this file answers is narrow on purpose — **does a list request reach the task
//! port with the parent turn that owns it, and does a caller who cannot prove that turn get a
//! refusal instead of somebody else's rows**. The rows themselves are the backend's fact; the
//! harness's own test (`pet-harness/tests/task_list_rpc.rs`) proves them against two real
//! children.

use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use pet_kernel::event::EventEnvelope;
use pet_kernel::ports::AcceptanceReceipt;
use pet_kernel::{AcceptOutcome, Identity};
use pet_rpc::{
    ApprovalOutcome, ApprovalRespondRequest, Backend, CancelOutcome, EndpointMode, RpcCode,
    RpcFault, Server, ServiceInfo, SessionSummaryData, TaskPort,
};

const PROFILE: &str = "profile:stub";
const SESSION: &str = "session:s1";
const BRANCH: &str = "branch:b1";

/// A task port that answers from a tiny in-memory table and remembers what it was asked.
struct StubTaskPort {
    /// `taskId` → `(parentTurnId, phase, resultRevision)`.
    rows: Mutex<Vec<(String, String, String, u64)>>,
    /// `(turnId, sessionId)` of every `list` the port answered, in order.
    listed: Mutex<Vec<(String, String)>>,
}

impl StubTaskPort {
    fn new(rows: &[(&str, &str, &str, u64)]) -> Arc<StubTaskPort> {
        Arc::new(StubTaskPort {
            rows: Mutex::new(
                rows.iter()
                    .map(|(task, turn, phase, revision)| {
                        (
                            task.to_string(),
                            turn.to_string(),
                            phase.to_string(),
                            *revision,
                        )
                    })
                    .collect(),
            ),
            listed: Mutex::new(Vec::new()),
        })
    }

    fn listed(&self) -> Vec<(String, String)> {
        self.listed.lock().expect("listed").clone()
    }
}

fn identity_of(params: &Value) -> Result<Identity, RpcFault> {
    serde_json::from_value(params["identity"].clone())
        .map_err(|error| RpcFault::new(RpcCode::InvalidParams, format!("identity shape: {error}")))
}

impl TaskPort for StubTaskPort {
    fn list(&self, params: &Value) -> Result<Value, RpcFault> {
        let identity = identity_of(params)?;
        let turn = identity.turn_id.clone().unwrap_or_default();
        self.listed
            .lock()
            .expect("listed")
            .push((turn.clone(), identity.session_id.clone()));
        let rows = self.rows.lock().expect("rows");
        let children: Vec<Value> = rows
            .iter()
            .filter(|(_, parent, _, _)| parent == &turn)
            .map(|(task, parent, phase, revision)| {
                json!({
                    "taskId": task,
                    "parentTurnId": parent,
                    "childSessionId": format!("session:{task}"),
                    "workspaceMode": "read_only",
                    "phase": phase,
                    "reservedRequests": 2,
                    "lastProgress": {"note": "model", "atMs": 7},
                    "result": if *phase == "settled" {
                        json!({
                            "taskId": task,
                            "parentTurnId": parent,
                            "resultRevision": revision,
                            "status": "committed",
                            "summary": "done",
                        })
                    } else {
                        Value::Null
                    },
                })
            })
            .collect();
        Ok(json!({
            "kind": "taskList",
            "parentTurnId": turn,
            "maxChildren": 2,
            "workRequestLimit": 2,
            "poolRequestLimit": 3,
            "children": children,
        }))
    }

    fn read(&self, _params: &Value) -> Result<Value, RpcFault> {
        Err(RpcFault::new(
            RpcCode::MethodNotFound,
            "this stub reads no child",
        ))
    }

    fn cancel<'a>(
        &'a self,
        _params: &'a Value,
    ) -> pet_kernel::ports::BoxFut<'a, Result<Value, RpcFault>> {
        Box::pin(async move {
            Err(RpcFault::new(
                RpcCode::MethodNotFound,
                "this stub cancels nothing",
            ))
        })
    }

    /// `task.list` is what this file is about; a resume here would be a second subject, so the
    /// stub refuses it the way a deployment without the capability does.
    fn resume<'a>(
        &'a self,
        _params: &'a Value,
    ) -> pet_kernel::ports::BoxFut<'a, Result<Value, RpcFault>> {
        Box::pin(async move {
            Err(RpcFault::new(
                RpcCode::MethodNotFound,
                "this stub resumes nothing",
            ))
        })
    }
}

/// A backend that owns nothing but tasks: every other answer is a neutral value, because these
/// tests never ask for one.
struct TaskOnlyBackend {
    port: Option<Arc<dyn TaskPort>>,
}

impl TaskOnlyBackend {
    fn new(port: Option<Arc<dyn TaskPort>>) -> Arc<TaskOnlyBackend> {
        Arc::new(TaskOnlyBackend { port })
    }
}

impl Backend for TaskOnlyBackend {
    fn service(&self) -> ServiceInfo {
        ServiceInfo {
            instance_id: "instance:stub".to_string(),
            instance_epoch: 3,
            profile_id: PROFILE.to_string(),
            endpoint_id: "endpoint:stub".to_string(),
            endpoint_mode: EndpointMode::Stdio,
            limits: pet_rpc::Limits::default(),
            features: vec!["events.durable".to_string()],
            server_started_at: pet_kernel::time::now_rfc3339_millis(),
            store_root: "D:/stub/store".to_string(),
            workspace_root: "D:/stub/workspace".to_string(),
            workspace_id: String::new(),
            backend_id: "backend:local-harness".to_string(),
            connection_id: None,
            server_pid: std::process::id() as u64,
        }
    }

    fn accept(
        &self,
        _identity: &Identity,
        _submission_id: &str,
        _payload: &Value,
        _client_digest: Option<&str>,
    ) -> Result<AcceptOutcome, RpcFault> {
        Err(RpcFault::new(
            RpcCode::MethodNotFound,
            "this stub accepts no submissions",
        ))
    }

    fn start_turn(
        &self,
        _identity: &Identity,
        _receipt: &AcceptanceReceipt,
        _submission_id: &str,
        _payload: &Value,
    ) -> Result<Option<String>, RpcFault> {
        Ok(None)
    }

    fn high_watermark(&self, _session: &str, _branch: &str) -> Result<u64, RpcFault> {
        Ok(0)
    }

    fn oldest_available(&self, _session: &str, _branch: &str) -> Result<u64, RpcFault> {
        Ok(1)
    }

    fn read_events(
        &self,
        _session: &str,
        _branch: &str,
        _from: u64,
        _limit: u32,
    ) -> Result<Vec<EventEnvelope>, RpcFault> {
        Ok(Vec::new())
    }

    fn cancel(
        &self,
        _identity: &Identity,
        _expected_turn: Option<&str>,
        _reason: &str,
    ) -> Result<CancelOutcome, RpcFault> {
        Err(RpcFault::new(
            RpcCode::MethodNotFound,
            "this stub cancels nothing",
        ))
    }

    fn running_turn(&self, _session: &str, _branch: &str) -> Option<String> {
        None
    }

    fn display_snapshot(&self, _session: &str, _branch: &str) -> Option<Value> {
        None
    }

    fn respond_approval(
        &self,
        request: &ApprovalRespondRequest,
    ) -> Result<ApprovalOutcome, RpcFault> {
        Ok(ApprovalOutcome {
            request_id: request.request_id.clone(),
            resolved: false,
            late: false,
            turn_ended: false,
            audit_only: false,
        })
    }

    fn list_sessions(
        &self,
        _profile_id: &str,
        _backend_id: &str,
        _after: Option<(&str, &str)>,
        _limit: u32,
    ) -> Result<Vec<SessionSummaryData>, RpcFault> {
        Ok(Vec::new())
    }

    fn read_referenced_blob(
        &self,
        _profile_id: &str,
        _digest: &str,
    ) -> Result<Option<Vec<u8>>, RpcFault> {
        Ok(None)
    }

    fn turn_usage(
        &self,
        _session: &str,
        _branch: &str,
        _turn_id: Option<&str>,
        _limit_rows: u32,
    ) -> Result<Option<pet_rpc::TurnUsageData>, RpcFault> {
        Ok(None)
    }

    fn reconcile_operation(
        &self,
        _request: &pet_loop::ReconcileRequest,
    ) -> Result<pet_rpc::ReconcileReply, RpcFault> {
        Err(RpcFault::new(
            RpcCode::MethodNotFound,
            "this stub reconciles nothing",
        ))
    }

    fn task_port(&self) -> Option<Arc<dyn TaskPort>> {
        self.port.clone()
    }

    fn shutdown(&self) {}
}

// ---------------------------------------------------------------------------
// plumbing
// ---------------------------------------------------------------------------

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
        let deadline = std::time::Instant::now() + Duration::from_secs(10);
        while std::time::Instant::now() < deadline {
            let Some(frame) = self.read_frame().await else {
                panic!("the server closed before answering {method}");
            };
            if frame.get("id") == Some(&json!(id)) {
                return frame;
            }
        }
        panic!("no answer to {method}");
    }
}

fn start(port: Option<Arc<dyn TaskPort>>) -> Client {
    let server = Server::new(TaskOnlyBackend::new(port));
    let (server_side, client_side) = tokio::io::duplex(64 * 1024);
    tokio::spawn(async move {
        let _ = pet_rpc::serve_stream(server, server_side).await;
    });
    Client::new(client_side)
}

fn identity() -> Identity {
    Identity::new(
        PROFILE,
        "instance:stub",
        3,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
}

fn list_params(turn: Option<&str>) -> Value {
    let mut identity = identity();
    if let Some(turn) = turn {
        identity = identity.with_turn(turn);
    }
    json!({"identity": identity.to_value()})
}

// ---------------------------------------------------------------------------
// tests
// ---------------------------------------------------------------------------

/// The parent turn reaches the port, and the port's rows come back as asked — the protocol
/// layer adds a `kind` and nothing else.
#[tokio::test(flavor = "multi_thread")]
async fn the_parent_turn_of_a_task_list_reaches_the_task_port_intact() {
    let port = StubTaskPort::new(&[
        ("task:7-0001", "turn:t1", "running", 0),
        ("task:7-0002", "turn:t1", "settled", 1),
        ("task:7-0003", "turn:t2", "running", 0),
    ]);
    let mut client = start(Some(Arc::clone(&port) as Arc<dyn TaskPort>));
    client.hello().await;

    let answer = client.call("task.list", list_params(Some("turn:t1"))).await;
    assert!(
        answer.get("error").is_none(),
        "a well-formed list is answered: {answer}"
    );
    let result = &answer["result"];
    assert_eq!(result["kind"], "taskList", "{answer}");
    assert_eq!(result["parentTurnId"], "turn:t1", "{answer}");
    let children = result["children"].as_array().expect("children");
    assert_eq!(children.len(), 2, "only this turn's children: {answer}");
    assert_eq!(children[0]["taskId"], "task:7-0001");
    assert_eq!(children[1]["taskId"], "task:7-0002");
    assert_eq!(
        children[1]["result"]["resultRevision"], 1,
        "the settled child states the revision that settled it: {answer}"
    );
    assert_eq!(
        port.listed(),
        vec![("turn:t1".to_string(), SESSION.to_string())],
        "the port was asked once, for the turn (and session) the caller named"
    );
}

/// A list that names no turn cannot be ownership-checked, so it is refused before the port is
/// touched. The reason is on the fault, because a client has to tell "you forgot the turn" from
/// "this turn is not yours".
#[tokio::test(flavor = "multi_thread")]
async fn a_task_list_without_a_turn_is_refused_before_the_port_is_asked() {
    let port = StubTaskPort::new(&[("task:7-0001", "turn:t1", "running", 0)]);
    let mut client = start(Some(Arc::clone(&port) as Arc<dyn TaskPort>));
    client.hello().await;

    let answer = client.call("task.list", list_params(None)).await;
    assert_eq!(answer["error"]["code"], -32602, "{answer}");
    assert_eq!(
        answer["error"]["data"]["reason"], "identity_turn_missing",
        "{answer}"
    );
    assert!(
        port.listed().is_empty(),
        "a request that cannot be scoped never reaches the port: {:?}",
        port.listed()
    );
}

/// `task.list` takes no `taskId`: a client must not be able to smuggle a single-child read (or a
/// stop) through the list's shape.
#[tokio::test(flavor = "multi_thread")]
async fn a_task_list_carrying_another_methods_field_is_refused() {
    let port = StubTaskPort::new(&[]);
    let mut client = start(Some(Arc::clone(&port) as Arc<dyn TaskPort>));
    client.hello().await;

    let mut params = list_params(Some("turn:t1"));
    params["taskId"] = json!("task:7-0001");
    let answer = client.call("task.list", params).await;
    assert_eq!(answer["error"]["code"], -32602, "{answer}");
    assert!(
        port.listed().is_empty(),
        "the port is not asked with a shape it never agreed to"
    );
}

/// A backend with no task port does **not** answer "there are no children": it says the method
/// is not implemented, with the name of the backend, so a page cannot mistake "off" for "empty".
#[tokio::test(flavor = "multi_thread")]
async fn a_backend_without_tasks_says_so_instead_of_returning_no_children() {
    let mut client = start(None);
    client.hello().await;

    let answer = client.call("task.list", list_params(Some("turn:t1"))).await;
    assert_eq!(answer["error"]["code"], -32601, "{answer}");
    assert!(
        answer["error"]["data"]["implementedIn"].is_string(),
        "which backend could not answer is part of the refusal: {answer}"
    );
}

impl Client {
    async fn hello(&mut self) {
        let id = self.next_id;
        self.next_id += 1;
        self.send(&json!({
            "jsonrpc": "2.0",
            "id": id,
            "method": "hello",
            "params": {
                "protocolVersion": "ipc/1",
                "minProtocolVersion": "ipc/1",
                "clientKind": "test",
                "clientVersion": "1",
                "features": [],
                "transport": "windows-named-pipe",
            },
        }))
        .await;
        let deadline = std::time::Instant::now() + Duration::from_secs(10);
        while std::time::Instant::now() < deadline {
            let Some(frame) = self.read_frame().await else {
                panic!("the server closed before answering hello");
            };
            if frame.get("id") == Some(&json!(id)) {
                assert_eq!(frame["result"]["kind"], "hello", "{frame}");
                return;
            }
        }
        panic!("no answer to hello");
    }
}
