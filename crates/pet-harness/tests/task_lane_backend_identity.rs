//! Lane facts for task results, messages, exec acceptance and consumption name the target
//! branch's real history domain: the default Harness writes `backend:local-harness`, a real
//! child writes `backend:child`.
//!
//! A clear through the real `history.invalidate` RPC must hide those facts on every surface
//! (RPC, model tools, recall and async adoption) after normal consumption, after a partial ACK
//! failure, across a restart and through a fork. The fixture never names a lane backend: every
//! lane fact is written by the real parent/child runners and services.

use std::collections::BTreeSet;
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use pet_harness::async_inputs::AsyncInputs;
use pet_harness::background_journal::StoreBackgroundJournal;
use pet_harness::recall_source::StoreRecall;
use pet_harness::task_messages::read_task_branch;
use pet_harness::tasks::{TaskControlBridge, TaskWiring};
use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::{Category, Outcome};
use pet_kernel::ports::{
    AsyncInputSource, BoxFut, CapabilityState, ChildAdoption, ChildResultSource, ChildTurnScope,
    FinishReason, ModelCapabilities, ModelLimits, Provider, ProviderError, ProviderOutcome,
    ProviderRequest, ProviderSink, Role, Tool, ToolContext, Usage,
};
use pet_kernel::time::{format_rfc3339_millis, now_epoch_millis};
use pet_kernel::{CancelToken, Identity};
use pet_providers::{Script, ScriptedProvider};
use pet_store::{NewEvent, Store};
use pet_tools::background::{BackgroundJournal, ExecEndedRecord, ExecStartRecord};
use pet_tools::tasks::{TaskControl, TaskList, TaskRead};
use pet_tools::Recall;

const SESSION: &str = "session:lane-backend";
const MAIN: &str = "branch:main";
const TURN_ONE: &str = "turn:parent-one";
const TURN_TWO: &str = "turn:parent-two";

const CHILD_FINDING: &str = "CHILD-FINDING-SECRET detail";
const CHILD_RESULT: &str = "CHILD-FINAL-SECRET summary";
const GUIDANCE: &str = "GUIDANCE-SECRET focus on the parser";
const PARENT_FINAL: &str = "PARENT-FINAL-SECRET";

const LIMITS: ModelLimits = ModelLimits {
    context_window: 131_072,
    max_output_tokens: 8_192,
};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-lane-backend-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn scope_identity(harness: &Harness, branch: &str, turn: Option<&str>) -> Identity {
    let mut identity = harness.instance_identity();
    identity.session_id = SESSION.to_string();
    identity.branch_id = branch.to_string();
    identity.turn_id = turn.map(str::to_string);
    identity
}

fn tool_context(identity: &Identity) -> ToolContext {
    ToolContext {
        identity: identity.clone().with_operation("operation:lane-backend"),
        workspace_root: PathBuf::from("."),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

struct NoopFanout;

impl pet_rpc::Fanout for NoopFanout {
    fn durable(&self, _event: &pet_kernel::event::EventEnvelope) {}
    fn display(&self, _update: pet_rpc::DisplayFanout) {}
    fn diagnostic(&self, _identity: &Identity, _kind: &str, _note: &str) {}
    fn request_approval<'a>(
        &'a self,
        _request: pet_rpc::ApprovalFanoutRequest,
    ) -> BoxFut<'a, pet_rpc::ApprovalFanoutReply> {
        Box::pin(async {
            pet_rpc::ApprovalFanoutReply {
                reason: Some("no client is attached".to_string()),
                responder_connection_id: None,
                decision: pet_rpc::ApprovalFanoutDecision::Deny,
                responded_at: pet_kernel::time::now_rfc3339_millis(),
            }
        })
    }
}

// ---------------------------------------------------------------------------
// provider: one real parent turn spawning one real child, then plain turns
// ---------------------------------------------------------------------------

struct FlowProvider {
    requests: Mutex<Vec<ProviderRequest>>,
    delegate_calls: AtomicUsize,
    child_calls: AtomicUsize,
    send_done: AtomicBool,
    send_notify: tokio::sync::Notify,
}

impl FlowProvider {
    fn new() -> Arc<FlowProvider> {
        Arc::new(FlowProvider {
            requests: Mutex::new(Vec::new()),
            delegate_calls: AtomicUsize::new(0),
            child_calls: AtomicUsize::new(0),
            send_done: AtomicBool::new(false),
            send_notify: tokio::sync::Notify::new(),
        })
    }

    fn requests(&self) -> Vec<ProviderRequest> {
        self.requests.lock().expect("requests").clone()
    }

    fn record(&self, request: &ProviderRequest) {
        self.requests
            .lock()
            .expect("requests")
            .push(request.clone());
    }
}

fn text_of_request(request: &ProviderRequest) -> String {
    request
        .messages
        .iter()
        .map(|message| message.text.as_str())
        .collect::<Vec<_>>()
        .join("\n---\n")
}

fn user_text_contains(request: &ProviderRequest, needle: &str) -> bool {
    request
        .messages
        .iter()
        .any(|message| message.role == Role::User && message.text.contains(needle))
}

fn is_child_request(request: &ProviderRequest) -> bool {
    request.messages.iter().any(|message| {
        message.role == Role::System && message.text.contains("You are a child task")
    })
}

fn extract_task_id(text: &str) -> Option<String> {
    let key = text.find("\"taskId\"")?;
    let rest = &text[key..];
    let colon = rest.find(':')?;
    let after = rest[colon + 1..].trim_start();
    let after = after.strip_prefix('"')?;
    let end = after.find('"')?;
    Some(after[..end].to_string())
}

fn tool_turn(
    sink: &mut dyn ProviderSink,
    name: &str,
    arguments: Value,
) -> Result<ProviderOutcome, ProviderError> {
    let draft = pet_kernel::ports::ToolCallDraft {
        call_index: 0,
        tool_name: name.to_string(),
        arguments,
    };
    sink.on_tool_call(draft.clone());
    sink.on_usage(Usage::reported(10, 5));
    Ok(ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(10, 5),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![draft],
        attempts: 1,
    })
}

fn text_turn(sink: &mut dyn ProviderSink, text: &str) -> Result<ProviderOutcome, ProviderError> {
    sink.on_text(text);
    sink.on_usage(Usage::reported(10, 5));
    Ok(ProviderOutcome {
        finish_reason: FinishReason::Stop,
        usage: Usage::reported(10, 5),
        text: text.to_string(),
        reasoning: String::new(),
        tool_calls: Vec::new(),
        attempts: 1,
    })
}

impl Provider for FlowProvider {
    fn provider_id(&self) -> &str {
        "test-lane-backend"
    }

    fn default_model_id(&self) -> &str {
        "test-lane-backend-model"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(LIMITS)
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        Some(ModelCapabilities::declared(
            LIMITS,
            CapabilityState::Supported,
            CapabilityState::Supported,
            CapabilityState::Unknown,
        ))
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            self.record(&request);
            if cancel.is_cancelled() {
                return Err(ProviderError::cancelled());
            }
            if is_child_request(&request) {
                let call = self.child_calls.fetch_add(1, Ordering::SeqCst) + 1;
                if call == 1 {
                    while !self.send_done.load(Ordering::SeqCst) {
                        self.send_notify.notified().await;
                    }
                    return tool_turn(
                        sink,
                        "task.respond",
                        json!({
                            "kind": "finding",
                            "summary": "CHILD-FINDING-SUMMARY",
                            "message": CHILD_FINDING,
                        }),
                    );
                }
                return text_turn(sink, CHILD_RESULT);
            }
            if user_text_contains(&request, "delegate the work") {
                let call = self.delegate_calls.fetch_add(1, Ordering::SeqCst) + 1;
                match call {
                    1 => tool_turn(
                        sink,
                        "task.spawn",
                        json!({
                            "task": "inspect the parser and report",
                            "workspaceMode": "read_only",
                            "budget": {"modelRequests": 8}
                        }),
                    ),
                    2 => {
                        let task_id = request
                            .messages
                            .iter()
                            .find_map(|message| {
                                (message.role == Role::Tool)
                                    .then(|| extract_task_id(&message.text))
                                    .flatten()
                            })
                            .expect("the spawn result names the task id");
                        self.send_done.store(true, Ordering::SeqCst);
                        self.send_notify.notify_one();
                        tool_turn(
                            sink,
                            "task.send",
                            json!({"taskId": task_id, "message": GUIDANCE}),
                        )
                    }
                    3 => tool_turn(sink, "wait", json!({"timeoutMs": 10_000})),
                    _ => text_turn(sink, PARENT_FINAL),
                }
            } else if user_text_contains(&request, "second turn anchor") {
                text_turn(sink, "TURN-TWO-ANSWER")
            } else {
                text_turn(sink, "POST-CLEAR-ANSWER")
            }
        })
    }
}

// ---------------------------------------------------------------------------
// real RPC server over a duplex stream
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

async fn start_rpc(harness: &Arc<Harness>) -> (Client, tokio::task::JoinHandle<()>) {
    let server = harness.server();
    let (server_side, client_side) = tokio::io::duplex(256 * 1024);
    let task = tokio::spawn(async move {
        let _ = pet_rpc::serve_stream(server, server_side).await;
    });
    let mut client = Client::new(client_side);
    client.hello().await;
    (client, task)
}

// ---------------------------------------------------------------------------
// helpers over the real harness
// ---------------------------------------------------------------------------

fn open_harness(root: &std::path::Path, provider: Arc<dyn Provider>) -> Arc<Harness> {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.fish_auto_review = false;
    Arc::new(
        Harness::open(config)
            .expect("harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(provider),
    )
}

/// A harness whose store carries a retention policy, so a test can drive `store.prune()`
/// during the mixed-domain scenario instead of relying on a background pass.
fn open_harness_with_retention(
    root: &std::path::Path,
    provider: Arc<dyn Provider>,
    retention_events: u64,
    retention_seconds: u64,
) -> Arc<Harness> {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.fish_auto_review = false;
    config.limits.retention_events = retention_events;
    config.limits.retention_seconds = retention_seconds;
    Arc::new(
        Harness::open(config)
            .expect("harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(provider),
    )
}

async fn run_turn(
    harness: &Arc<Harness>,
    branch: &str,
    turn: &str,
    submission: &str,
    text: &str,
) -> String {
    let identity = scope_identity(harness, branch, Some(turn));
    let report = harness
        .run_once(
            identity,
            submission,
            &json!({"text": text}),
            TurnControl::headless(CancelToken::new()),
        )
        .await
        .expect("the turn completes");
    report.answer
}

use pet_loop::TurnControl;

async fn wait_child_settled(store: &Store, parent_turn: &str) {
    let deadline = Instant::now() + Duration::from_secs(20);
    loop {
        let settled = store
            .task_children(parent_turn)
            .expect("children")
            .iter()
            .any(|row| row.state == "settled");
        let results = store.task_results_in_scope(SESSION, MAIN).expect("results");
        if settled && !results.is_empty() {
            return;
        }
        assert!(
            Instant::now() < deadline,
            "the real child never settled with a visible result: children={:?} results={:?} events={:?}",
            store.task_children(parent_turn),
            store.task_results_in_scope(SESSION, MAIN),
            store.read_all_events(SESSION, MAIN).map(|events| events
                .iter()
                .map(|event| (event.category, event.payload["kind"].clone(), event.payload["outcome"].clone(), event.payload["reason"].clone()))
                .collect::<Vec<_>>())
        );
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
}

fn branch_events(store: &Store) -> Vec<pet_kernel::event::EventEnvelope> {
    store
        .read_events_of_category(Category::Branch)
        .expect("branch events")
}

fn find_event<'a>(
    events: &'a [pet_kernel::event::EventEnvelope],
    kind: &str,
    needle: &str,
) -> &'a pet_kernel::event::EventEnvelope {
    events
        .iter()
        .find(|event| {
            event.payload["kind"] == json!(kind)
                && (event.payload["message"]
                    .as_str()
                    .or_else(|| event.payload["summary"].as_str())
                    .is_some_and(|text| text.contains(needle))
                    || text_of_payload(&event.payload).contains(needle))
        })
        .unwrap_or_else(|| panic!("no `{kind}` event carrying `{needle}`"))
}

fn text_of_payload(payload: &Value) -> String {
    payload.to_string()
}

async fn model_read(harness: &Harness, identity: &Identity, task_id: &str) -> Option<Value> {
    let bridge = Arc::new(TaskControlBridge::new(
        harness.tasks(),
        TaskWiring::default(),
    ));
    let control: Arc<dyn TaskControl> = bridge;
    let tool = TaskRead::new(control);
    let ctx = tool_context(identity);
    let prepared = tool
        .prepare(&json!({"taskId": task_id}), &ctx)
        .expect("task.read prepares");
    let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
    execution
        .output
        .as_deref()
        .and_then(|bytes| serde_json::from_slice::<Value>(bytes).ok())
        .filter(|value| value.get("errorClass").is_none())
}

async fn model_list(harness: &Harness, identity: &Identity) -> Value {
    let bridge = Arc::new(TaskControlBridge::new(
        harness.tasks(),
        TaskWiring::default(),
    ));
    let control: Arc<dyn TaskControl> = bridge;
    let tool = TaskList::new(control);
    let ctx = tool_context(identity);
    let prepared = tool.prepare(&json!({}), &ctx).expect("task.list prepares");
    let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
    serde_json::from_slice(&execution.output.expect("list answer")).expect("list json")
}

async fn recall_by_id(store: &Store, identity: &Identity, event_id: &str) -> (bool, String) {
    let tool = Recall::new(StoreRecall::new(store.clone()).into_source());
    let ctx = tool_context(identity);
    let prepared = tool
        .prepare(&json!({"id": event_id}), &ctx)
        .expect("recall prepares");
    let execution = tool.execute(&prepared, ctx, CancelToken::new()).await;
    (
        execution.outcome == Outcome::Succeeded,
        String::from_utf8_lossy(execution.output.as_deref().unwrap_or_default()).to_string(),
    )
}

fn adoption(harness: &Harness, branch: &str) -> Option<ChildAdoption> {
    let inputs = AsyncInputs::new(
        harness.store().clone(),
        harness.tasks(),
        harness.background(),
    );
    ChildResultSource::adopted_for_turn(
        &inputs,
        &ChildTurnScope {
            session_id: SESSION.to_string(),
            branch_id: branch.to_string(),
            turn_id: "turn:next".to_string(),
        },
    )
}

async fn rpc_read(client: &mut Client, identity: &Identity, task_id: &str) -> Value {
    client
        .call(
            "task.read",
            json!({"identity": identity.to_value(), "taskId": task_id}),
        )
        .await
}

async fn rpc_list(client: &mut Client, identity: &Identity) -> Value {
    client
        .call("task.list", json!({"identity": identity.to_value()}))
        .await
}

async fn rpc_clear(client: &mut Client, identity: &Identity) -> Value {
    let answer = client
        .call(
            "history.invalidate",
            json!({"identity": identity.to_value(), "mode": "clear"}),
        )
        .await;
    assert!(
        answer.get("error").is_none(),
        "history.invalidate clear failed: {answer}"
    );
    answer
}

fn assert_no_lane_event_under_legacy_backend(store: &Store) {
    let lane: BTreeSet<&str> = [
        "task_result",
        "task_result_accepted",
        "task_guidance",
        "task_guidance_accepted",
        "task_response",
        "task_response_accepted",
        "background_started",
        "background_ended",
        "background_output_finalized",
        "background_accepted",
        "async_consumed",
    ]
    .into_iter()
    .collect();
    for event in branch_events(store) {
        let kind = event.payload["kind"].as_str().unwrap_or_default();
        if lane.contains(kind) {
            assert_ne!(
                event.identity.backend_id, "backend:harness",
                "lane fact `{kind}` wrote the legacy constant backend: {:?}",
                event.identity
            );
        }
    }
}

async fn assert_cleared_surfaces(
    harness: &Arc<Harness>,
    client: &mut Client,
    task_id: &str,
    result_event: &str,
    response_event: &str,
    guidance_event: &str,
    fork: Option<&str>,
) {
    let main_identity = scope_identity(harness, MAIN, Some(TURN_ONE));
    let rpc = rpc_read(client, &main_identity, task_id).await;
    assert!(
        rpc.get("error").is_some(),
        "RPC task.read resurrected a cleared result: {rpc}"
    );
    let list = rpc_list(client, &main_identity).await;
    assert!(
        list["result"]["children"][0]["result"].is_null(),
        "RPC task.list resurrected a cleared result: {list}"
    );
    assert!(
        !list.to_string().contains(CHILD_RESULT),
        "no stale summary reaches the wire: {list}"
    );
    assert!(
        model_read(harness, &main_identity, task_id).await.is_none(),
        "model task.read resurrected a cleared result"
    );
    let model = model_list(harness, &main_identity).await;
    assert!(
        !model.to_string().contains(CHILD_RESULT),
        "model task.list resurrected a cleared result: {model}"
    );
    let main_recall = scope_identity(harness, MAIN, Some(TURN_TWO));
    for event_id in [result_event, response_event] {
        let (ok, body) = recall_by_id(harness.store(), &main_recall, event_id).await;
        assert!(!ok, "recall read a cleared record {event_id}: {body}");
        assert!(
            !body.contains("SECRET"),
            "recall leaked a cleared secret: {body}"
        );
    }
    assert!(
        adoption(harness, MAIN).is_none(),
        "async adoption resurrected cleared inputs on main"
    );
    if let Some(branch) = fork {
        let fork_identity = scope_identity(harness, branch, Some(TURN_TWO));
        assert!(
            model_read(harness, &fork_identity, task_id).await.is_none(),
            "model task.read resurrected a cleared result on the fork"
        );
        let (ok, body) = recall_by_id(harness.store(), &fork_identity, response_event).await;
        assert!(
            !ok,
            "recall read the cleared response through the fork: {body}"
        );
        let (ok, body) = recall_by_id(harness.store(), &fork_identity, guidance_event).await;
        assert!(
            !ok || !body.contains("GUIDANCE-SECRET"),
            "recall leaked cleared guidance through the fork: {body}"
        );
        assert!(
            adoption(harness, branch).is_none(),
            "async adoption resurrected cleared inputs on the fork"
        );
    }
}

// ---------------------------------------------------------------------------
// 1. normal consumption, fork, clear, restart
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn default_harness_lane_facts_follow_target_history_domain_and_clear_hides_all_surfaces() {
    let root = temp_root("normal");
    let provider = FlowProvider::new();
    let harness = open_harness(&root, provider.clone());
    let (mut client, server_task) = start_rpc(&harness).await;

    run_turn(
        &harness,
        MAIN,
        TURN_ONE,
        "submission:turn-one",
        "delegate the work",
    )
    .await;
    wait_child_settled(harness.store(), TURN_ONE).await;
    // Second real turn consumes any input the first request did not carry.
    run_turn(
        &harness,
        MAIN,
        TURN_TWO,
        "submission:turn-two",
        "second turn anchor",
    )
    .await;

    let store = harness.store().clone();
    let child = store.task_children(TURN_ONE).expect("children")[0].clone();
    let task_id = child.task_id.clone();
    let branch_lane = branch_events(&store);
    assert_no_lane_event_under_legacy_backend(&store);

    let result_event = find_event(&branch_lane, "task_result", "CHILD-FINAL-SECRET").clone();
    let response_event = find_event(&branch_lane, "task_response", "CHILD-FINDING-SECRET").clone();
    let guidance_event = find_event(&branch_lane, "task_guidance", "GUIDANCE-SECRET").clone();
    assert_eq!(
        result_event.identity.backend_id, "backend:local-harness",
        "the parent result names the parent branch's domain: {:?}",
        result_event.identity
    );
    assert_eq!(result_event.identity.session_id, SESSION);
    assert_eq!(result_event.identity.branch_id, MAIN);
    assert_eq!(
        response_event.identity.backend_id, "backend:local-harness",
        "the parent response names the parent branch's domain: {:?}",
        response_event.identity
    );
    assert_eq!(
        guidance_event.identity.backend_id, "backend:child",
        "guidance on the child branch names the child's domain: {:?}",
        guidance_event.identity
    );
    assert_eq!(guidance_event.identity.session_id, child.child_session_id);

    let consumed: Vec<&pet_kernel::event::EventEnvelope> = branch_lane
        .iter()
        .filter(|event| event.payload["kind"] == json!("async_consumed"))
        .collect();
    assert!(!consumed.is_empty(), "served replies record consumption");
    for event in &consumed {
        if event.identity.session_id == SESSION {
            assert_eq!(event.identity.backend_id, "backend:local-harness");
        } else {
            assert_eq!(event.identity.backend_id, "backend:child");
        }
    }
    let result_accepted = branch_lane
        .iter()
        .filter(|event| event.payload["kind"] == json!("task_result_accepted"))
        .collect::<Vec<_>>();
    assert!(!result_accepted.is_empty(), "the result has its legacy ACK");
    assert!(result_accepted
        .iter()
        .all(|event| event.identity.backend_id == "backend:local-harness"));

    // Before clear: RPC, model tools, recall and adoption agree.
    let main_turn_one = scope_identity(&harness, MAIN, Some(TURN_ONE));
    let rpc = rpc_read(&mut client, &main_turn_one, &task_id).await;
    assert_eq!(
        rpc["result"]["result"]["summary"], CHILD_RESULT,
        "RPC task.read before clear: {rpc}"
    );
    let list = rpc_list(&mut client, &main_turn_one).await;
    assert_eq!(
        list["result"]["children"][0]["result"]["summary"], CHILD_RESULT,
        "{list}"
    );
    assert_eq!(
        model_read(&harness, &main_turn_one, &task_id)
            .await
            .expect("model read before clear")["summary"],
        CHILD_RESULT
    );
    let model = model_list(&harness, &main_turn_one).await;
    assert_eq!(
        model["children"][0]["result"]["summary"], CHILD_RESULT,
        "{model}"
    );
    let main_turn_two = scope_identity(&harness, MAIN, Some(TURN_TWO));
    let (ok, body) = recall_by_id(&store, &main_turn_two, &response_event.event_id).await;
    assert!(ok && body.contains("CHILD-FINDING-SECRET"), "{body}");
    assert!(
        adoption(&harness, MAIN).is_none(),
        "consumed inputs are not offered again"
    );

    // A background terminal accepted by the real async-input source writes its acceptance
    // into the same parent history domain, never the legacy constant backend.
    let exec_identity = scope_identity(&harness, MAIN, Some(TURN_ONE));
    let journal = StoreBackgroundJournal::new(store.clone());
    let start = journal
        .started(&ExecStartRecord {
            identity: exec_identity.clone(),
            task_id: "bg-lane".to_string(),
            program: "worker".to_string(),
            args: Vec::new(),
            cwd: std::env::temp_dir().display().to_string(),
        })
        .expect("background started");
    journal
        .ended(&ExecEndedRecord {
            identity: exec_identity,
            task_id: "bg-lane".to_string(),
            revision: start.revision,
            program: "worker".to_string(),
            status: "completed",
            exit_code: Some(0),
            stop_reason: None,
            stdout_ref: None,
            stderr_ref: None,
        })
        .expect("background ended");
    let exec_inputs = AsyncInputs::new(store.clone(), harness.tasks(), harness.background());
    let exec_scope = ChildTurnScope {
        session_id: SESSION.to_string(),
        branch_id: MAIN.to_string(),
        turn_id: "turn:next".to_string(),
    };
    let exec_adoption = ChildResultSource::adopted_for_turn(&exec_inputs, &exec_scope)
        .expect("the exec terminal is offered");
    assert!(
        exec_adoption
            .refs
            .iter()
            .any(|receipt| receipt == "exec:bg-lane@1"),
        "{:?}",
        exec_adoption.refs
    );
    AsyncInputSource::accepted(&exec_inputs, &exec_scope, &exec_adoption.refs);
    let exec_accepted = branch_events(&store)
        .into_iter()
        .find(|event| {
            event.payload["kind"] == json!("background_accepted")
                && event.payload["taskId"] == json!("bg-lane")
        })
        .expect("background acceptance written");
    assert_eq!(exec_accepted.identity.backend_id, "backend:local-harness");
    assert_eq!(exec_accepted.identity.session_id, SESSION);
    assert_eq!(exec_accepted.identity.branch_id, MAIN);
    assert_eq!(
        exec_accepted.identity.instance_epoch,
        store.instance_epoch(),
        "the acceptance names the consuming instance"
    );
    assert!(
        adoption(&harness, MAIN).is_none(),
        "the accepted exec terminal is not offered again"
    );
    drop(exec_inputs);
    drop(journal);

    // Fork at the second user message: the first turn (and its result/messages) is inherited.
    let anchor = store
        .read_all_events(SESSION, MAIN)
        .expect("events")
        .into_iter()
        .rev()
        .find(|event| {
            event.category == Category::UserIntent
                && event.identity.turn_id.as_deref() == Some(TURN_TWO)
        })
        .expect("the second turn's user record");
    let recall = harness
        .recall_message(&main_turn_two, &anchor.event_id)
        .await
        .expect("the real recall forks the branch");
    assert_eq!(recall.status, "forked", "{recall:?}");
    let fork = recall.branch_id.clone().expect("a forked branch");
    assert_eq!(
        model_read(
            &harness,
            &scope_identity(&harness, &fork, Some(TURN_TWO)),
            &task_id
        )
        .await
        .expect("fork inherits the result")["summary"],
        CHILD_RESULT
    );
    let (ok, body) = recall_by_id(
        &store,
        &scope_identity(&harness, &fork, Some(TURN_TWO)),
        &response_event.event_id,
    )
    .await;
    assert!(ok && body.contains("CHILD-FINDING-SECRET"), "{body}");
    assert!(adoption(&harness, &fork).is_none());

    // Clear through the real history RPC using the harness's real identity.
    rpc_clear(&mut client, &main_turn_two).await;
    assert_cleared_surfaces(
        &harness,
        &mut client,
        &task_id,
        &result_event.event_id,
        &response_event.event_id,
        &guidance_event.event_id,
        Some(&fork),
    )
    .await;

    // Restart: same store, new instance epoch, cleared rows stay hidden and never re-inject.
    drop(client);
    server_task.abort();
    let _ = server_task.await;
    harness.attach_fanout(Arc::new(NoopFanout));
    drop(store);
    drop(harness);
    let harness = open_harness(&root, provider.clone());
    let (mut client, server_task) = start_rpc(&harness).await;
    let restarted_store = harness.store().clone();
    assert!(
        restarted_store
            .task_results_in_scope(SESSION, MAIN)
            .expect("results")
            .is_empty(),
        "a cleared result stays hidden after restart"
    );
    assert_cleared_surfaces(
        &harness,
        &mut client,
        &task_id,
        &result_event.event_id,
        &response_event.event_id,
        &guidance_event.event_id,
        Some(&fork),
    )
    .await;
    let before = provider.requests().len();
    run_turn(
        &harness,
        MAIN,
        "turn:parent-restart",
        "submission:turn-restart",
        "after restart",
    )
    .await;
    let requests = provider.requests();
    let post = requests[before..]
        .iter()
        .filter(|request| !is_child_request(request))
        .map(text_of_request)
        .collect::<Vec<_>>();
    assert!(!post.is_empty(), "the restarted turn made a request");
    for text in &post {
        for secret in [
            "CHILD-FINAL-SECRET",
            "CHILD-FINDING-SECRET",
            "GUIDANCE-SECRET",
        ] {
            assert!(
                !text.contains(secret),
                "a cleared secret reached the post-restart model request: {text}"
            );
        }
    }
    assert!(
        restarted_store
            .read_events_of_category(Category::Branch)
            .expect("events")
            .iter()
            .filter(|event| event.identity.turn_id.as_deref() == Some("turn:parent-restart"))
            .all(|event| event.identity.backend_id == "backend:local-harness"),
        "new lane facts after restart use the default Harness domain"
    );

    drop(client);
    server_task.abort();
    let _ = server_task.await;
    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 2. partial ACK failure: consumption alone still prevents resurrection
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn partial_ack_failure_consumption_and_clear_stay_in_one_history_domain() {
    let root = temp_root("partial-ack");
    let provider = FlowProvider::new();
    let harness = open_harness(&root, provider.clone());
    let (mut client, server_task) = start_rpc(&harness).await;

    // The legacy ACK writes fail while the served reply's `async_consumed` facts commit.
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
        .expect("raw connection");
    raw.execute_batch(
        "CREATE TRIGGER refuse_task_ack BEFORE INSERT ON events \
         WHEN json_extract(NEW.envelope, '$.payload.kind') IN \
              ('task_result_accepted','task_response_accepted','task_guidance_accepted') \
         BEGIN SELECT RAISE(ABORT, 'task ACK refused for this test'); END;",
    )
    .expect("ACK refusal trigger");

    run_turn(
        &harness,
        MAIN,
        TURN_ONE,
        "submission:turn-one",
        "delegate the work",
    )
    .await;
    wait_child_settled(harness.store(), TURN_ONE).await;
    run_turn(
        &harness,
        MAIN,
        TURN_TWO,
        "submission:turn-two",
        "second turn anchor",
    )
    .await;

    let store = harness.store().clone();
    let task_id = store.task_children(TURN_ONE).expect("children")[0]
        .task_id
        .clone();
    let branch_lane = branch_events(&store);
    assert_no_lane_event_under_legacy_backend(&store);
    let result_event = find_event(&branch_lane, "task_result", "CHILD-FINAL-SECRET").clone();
    let response_event = find_event(&branch_lane, "task_response", "CHILD-FINDING-SECRET").clone();
    let guidance_event = find_event(&branch_lane, "task_guidance", "GUIDANCE-SECRET").clone();
    assert!(
        !branch_lane.iter().any(|event| matches!(
            event.payload["kind"].as_str(),
            Some("task_result_accepted" | "task_response_accepted" | "task_guidance_accepted")
        )),
        "the refusal really prevented every legacy ACK write"
    );
    let consumed = branch_lane
        .iter()
        .filter(|event| event.payload["kind"] == json!("async_consumed"))
        .collect::<Vec<_>>();
    assert!(
        consumed
            .iter()
            .any(|event| event.identity.session_id == SESSION
                && event.identity.backend_id == "backend:local-harness"),
        "the parent consumption fact exists in the parent domain: {consumed:?}"
    );
    let received: BTreeSet<String> = consumed
        .iter()
        .filter_map(|event| event.payload["receipt"].as_str().map(str::to_string))
        .collect();
    assert!(received.iter().any(|receipt| receipt.starts_with(&task_id)));

    // Consumption alone keeps the offered inputs from returning, even without the legacy ACK.
    assert!(
        adoption(&harness, MAIN).is_none(),
        "consumed result/response must not be offered again without the legacy ACK"
    );
    let main_turn_one = scope_identity(&harness, MAIN, Some(TURN_ONE));
    let rpc = rpc_read(&mut client, &main_turn_one, &task_id).await;
    assert_eq!(rpc["result"]["result"]["summary"], CHILD_RESULT, "{rpc}");

    raw.execute_batch("DROP TRIGGER refuse_task_ack;")
        .expect("drop trigger");
    drop(raw);

    let main_turn_two = scope_identity(&harness, MAIN, Some(TURN_TWO));
    rpc_clear(&mut client, &main_turn_two).await;
    assert_cleared_surfaces(
        &harness,
        &mut client,
        &task_id,
        &result_event.event_id,
        &response_event.event_id,
        &guidance_event.event_id,
        None,
    )
    .await;

    drop(client);
    server_task.abort();
    let _ = server_task.await;
    harness.attach_fanout(Arc::new(NoopFanout));
    drop(store);
    drop(harness);
    let harness = open_harness(&root, provider.clone());
    let (mut client, server_task) = start_rpc(&harness).await;
    assert_cleared_surfaces(
        &harness,
        &mut client,
        &task_id,
        &result_event.event_id,
        &response_event.event_id,
        &guidance_event.event_id,
        None,
    )
    .await;
    assert!(
        adoption(&harness, MAIN).is_none(),
        "a partial-ACK consumption never resurrects the cleared result after restart"
    );
    drop(client);
    server_task.abort();
    let _ = server_task.await;
    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 3. compatibility: legacy wrong-backend lane rows are hidden by a real clear
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn clear_compatibility_hides_legacy_constant_backend_lane_rows() {
    let root = temp_root("legacy");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![])));
    let harness = open_harness(&root, provider);
    let store = harness.store().clone();
    let real = scope_identity(&harness, MAIN, Some("turn:real"));
    store
        .record_turn_start(&real, "turn:real", None)
        .expect("turn recorded");
    // The real domain already owns history on this branch (an upgraded session is not
    // legacy-only), so the real clear has its own coordinates plus the compatibility boundary.
    let real_lane = NewEvent::new(
        "event:real-background-start",
        Category::Branch,
        &real,
        json!({
            "kind": "background_started",
            "taskId": "bg-real",
            "revision": 1,
            "program": "probe",
        }),
    );
    store
        .append_events(vec![real_lane])
        .expect("real event written");
    store
        .publish_through(SESSION, MAIN, 1)
        .expect("real event published");
    let mut legacy = real.clone();
    legacy.backend_id = "backend:harness".to_string();
    legacy.turn_id = Some("turn:legacy".to_string());
    let legacy_guidance = NewEvent::new(
        "event:legacy-guidance",
        Category::Branch,
        &legacy,
        json!({
            "kind": "task_guidance",
            "taskId": "task:legacy",
            "runGeneration": 1,
            "messageId": "message:legacy",
            "message": "LEGACY-GUIDANCE-SECRET",
            "parentTurnId": "turn:real",
            "sourceKind": "integration",
            "source": "coordinator",
        }),
    );
    let legacy_result = NewEvent::new(
        "event:legacy-result",
        Category::Branch,
        &legacy,
        json!({
            "kind": "task_result",
            "taskId": "task:legacy",
            "resultRevision": 1,
            "parentTurnId": "turn:real",
            "resultKind": "committed",
            "summary": "LEGACY-RESULT-SECRET",
            "resultRef": "task-result://task:legacy/1",
            "artifactRefs": "[]",
            "verificationState": "unverified",
            "baseDigest": null,
            "changedPaths": "[]",
            "requestsUsed": 1,
            "recordedAt": "2026-12-21T00:01:00.000Z",
            "origin": null,
        }),
    );
    let written = store
        .append_events(vec![legacy_guidance, legacy_result])
        .expect("legacy events written");
    let tail = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    store
        .publish_through(SESSION, MAIN, tail)
        .expect("legacy events published");

    assert_eq!(
        read_task_branch(&store, SESSION, MAIN)
            .expect("read branch")
            .guidance
            .len(),
        1,
        "the legacy guidance is visible before the clear"
    );
    assert_eq!(
        store
            .task_results_in_scope(SESSION, MAIN)
            .expect("results")
            .len(),
        1,
        "the legacy result is visible before the clear"
    );
    let (ok, body) = recall_by_id(&store, &real, "event:legacy-guidance").await;
    assert!(ok && body.contains("LEGACY-GUIDANCE-SECRET"), "{body}");

    let (mut client, server_task) = start_rpc(&harness).await;
    rpc_clear(&mut client, &real).await;
    assert!(
        read_task_branch(&store, SESSION, MAIN)
            .expect("read branch")
            .guidance
            .is_empty(),
        "the real clear hides legacy guidance"
    );
    assert!(
        store
            .task_results_in_scope(SESSION, MAIN)
            .expect("results")
            .is_empty(),
        "the real clear hides the legacy result"
    );
    let (ok, body) = recall_by_id(&store, &real, "event:legacy-guidance").await;
    assert!(!ok && !body.contains("LEGACY-GUIDANCE-SECRET"), "{body}");
    let (ok, body) = recall_by_id(&store, &real, "event:legacy-result").await;
    assert!(!ok && !body.contains("LEGACY-RESULT-SECRET"), "{body}");

    drop(client);
    server_task.abort();
    let _ = server_task.await;
    drop(store);
    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// 4. atomic legacy compatibility: failure, legacy-only coordinates, legacy index
// ---------------------------------------------------------------------------

const CLEAR_BEFORE_COMMIT_SEAM: &str = "store.history_invalidate.before_commit";
const CLEAR_KILL_CHILD: &str = "ASTRA_R3_CLEAR_KILL_CHILD";
const CLEAR_KILL_ROOT: &str = "ASTRA_R3_CLEAR_KILL_ROOT";
const CLEAR_KILL_MARKER: &str = "ASTRA_R3_CLEAR_KILL_MARKER";

struct TwoDomainSeed {
    harness: Arc<Harness>,
    real: Identity,
    legacy: Identity,
}

fn empty_harness(root: &std::path::Path) -> Arc<Harness> {
    open_harness(
        root,
        Arc::new(ScriptedProvider::new(Script::new(vec![]))) as Arc<dyn Provider>,
    )
}

fn insert_legacy_result(root: &std::path::Path, turn: &str, task: &str, summary: &str) {
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
        .expect("raw open for legacy index");
    raw.execute(
        "INSERT INTO task_results \
         (task_id, parent_turn_id, result_revision, kind, summary, result_ref, \
          artifact_refs, verification_state, base_digest, changed_paths, requests_used, \
          recorded_at, consumed_at) \
         VALUES (?1, ?2, 1, 'committed', ?3, 'task-result://legacy/1', \
          '[]', 'unverified', '', '[]', 1, '2026-11-18T00:00:00.000Z', NULL)",
        rusqlite::params![task, turn, summary],
    )
    .expect("legacy index row inserted");
}

fn lane_guidance_event(event_id: &str, identity: &Identity, parent_turn: &str) -> NewEvent {
    NewEvent::new(
        event_id,
        Category::Branch,
        identity,
        json!({
            "kind": "task_guidance",
            "taskId": "task:legacy",
            "runGeneration": 1,
            "messageId": "message:legacy",
            "message": "LEGACY-GUIDANCE-SECRET",
            "parentTurnId": parent_turn,
            "sourceKind": "integration",
            "source": "coordinator",
        }),
    )
}

fn seed_two_domains(root: &std::path::Path) -> TwoDomainSeed {
    let harness = empty_harness(root);
    let store = harness.store().clone();
    let real = scope_identity(&harness, MAIN, Some("turn:real"));
    store
        .record_turn_start(&real, "turn:real", None)
        .expect("turn recorded");
    let real_event = NewEvent::new(
        "event:real-start",
        Category::Branch,
        &real,
        json!({
            "kind": "background_started",
            "taskId": "bg-real",
            "revision": 1,
            "program": "probe",
        }),
    );
    let mut legacy = real.clone();
    legacy.backend_id = "backend:harness".to_string();
    let legacy_guidance = lane_guidance_event("event:legacy-guidance", &legacy, "turn:real");
    let written = store
        .append_events(vec![real_event, legacy_guidance])
        .expect("seed events");
    let tail = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    store
        .publish_through(SESSION, MAIN, tail)
        .expect("seed published");
    insert_legacy_result(root, "turn:real", "task:legacy", "LEGACY-RESULT-SECRET");
    TwoDomainSeed {
        harness,
        real,
        legacy,
    }
}

fn seed_legacy_only(root: &std::path::Path) -> TwoDomainSeed {
    let harness = empty_harness(root);
    let store = harness.store().clone();
    let real = scope_identity(&harness, MAIN, Some("turn:old"));
    store
        .record_turn_start(&real, "turn:old", None)
        .expect("turn recorded");
    let mut legacy = real.clone();
    legacy.backend_id = "backend:harness".to_string();
    let legacy_guidance = lane_guidance_event("event:legacy-guidance", &legacy, "turn:old");
    let written = store
        .append_events(vec![legacy_guidance])
        .expect("legacy only event");
    let tail = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    store
        .publish_through(SESSION, MAIN, tail)
        .expect("legacy only published");
    insert_legacy_result(root, "turn:old", "task:legacy-index", "LEGACY-INDEX-SECRET");
    TwoDomainSeed {
        harness,
        real,
        legacy,
    }
}

fn assert_legacy_surfaces_hidden(store: &Store) {
    assert!(
        read_task_branch(store, SESSION, MAIN)
            .expect("read branch")
            .guidance
            .is_empty(),
        "cleared legacy guidance stays hidden"
    );
    assert!(
        store
            .task_results_in_scope(SESSION, MAIN)
            .expect("results")
            .is_empty(),
        "cleared legacy result index stays hidden"
    );
    assert!(
        store
            .task_results_unaccepted_in_scope(SESSION, MAIN)
            .expect("unaccepted")
            .is_empty(),
        "cleared legacy result is not offered as unaccepted"
    );
    assert!(
        store
            .task_result_in_scope(SESSION, MAIN, "task:legacy-index", 1)
            .expect("exact")
            .is_none(),
        "cleared legacy result is not readable by exact lookup"
    );
    assert!(
        store
            .task_latest_result_in_scope(SESSION, MAIN, "task:legacy-index")
            .expect("latest")
            .is_none(),
        "cleared legacy result is not readable as latest"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn failed_legacy_boundary_write_rolls_back_the_whole_clear() {
    let root = temp_root("atomic-failure");
    let seed = seed_two_domains(&root);
    let store = seed.harness.store().clone();
    let real = seed.real.clone();
    let legacy = seed.legacy.clone();
    assert_eq!(
        store.history_boundary(&real).expect("real boundary"),
        (0, false)
    );
    assert_eq!(
        store.history_boundary(&legacy).expect("legacy boundary"),
        (0, false)
    );
    assert_eq!(
        read_task_branch(&store, SESSION, MAIN)
            .expect("branch")
            .guidance
            .len(),
        1
    );
    assert_eq!(
        store
            .task_results_in_scope(SESSION, MAIN)
            .expect("results")
            .len(),
        1
    );
    assert!(store
        .branch_lane_events_in_lineage(SESSION, MAIN, &["background_started"])
        .expect("real lane")
        .iter()
        .any(|event| event.event_id == "event:real-start"));

    let raw = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
        .expect("raw open");
    raw.execute_batch(
        "CREATE TRIGGER refuse_legacy_boundary BEFORE INSERT ON recovery_audit \
         WHEN NEW.kind = 'history_memory_invalidated' \
          AND json_extract(NEW.detail, '$.backendId') = 'backend:harness' \
         BEGIN SELECT RAISE(ABORT, 'legacy boundary refused'); END;",
    )
    .expect("legacy boundary refusal trigger");

    let (mut client, server_task) = start_rpc(&seed.harness).await;
    let answer = client
        .call(
            "history.invalidate",
            json!({"identity": real.to_value(), "mode": "clear"}),
        )
        .await;
    assert!(
        answer.get("error").is_some(),
        "the refused legacy boundary must fail the clear: {answer}"
    );
    assert_eq!(
        store.history_boundary(&real).expect("real boundary"),
        (0, false),
        "a failed clear must not commit the main-domain boundary alone"
    );
    assert_eq!(
        store.history_boundary(&legacy).expect("legacy boundary"),
        (0, false),
        "a failed clear must not commit the compatibility boundary alone"
    );
    assert_eq!(
        read_task_branch(&store, SESSION, MAIN)
            .expect("branch")
            .guidance
            .len(),
        1,
        "legacy guidance remains visible after a failed clear"
    );
    assert_eq!(
        store
            .task_results_in_scope(SESSION, MAIN)
            .expect("results")
            .len(),
        1,
        "legacy result remains visible after a failed clear"
    );
    assert!(store
        .task_result_in_scope(SESSION, MAIN, "task:legacy", 1)
        .expect("exact")
        .is_some());
    assert!(store
        .branch_lane_events_in_lineage(SESSION, MAIN, &["background_started"])
        .expect("real lane")
        .iter()
        .any(|event| event.event_id == "event:real-start"));

    raw.execute_batch("DROP TRIGGER refuse_legacy_boundary;")
        .expect("drop trigger");
    drop(raw);
    drop(client);
    server_task.abort();
    let _ = server_task.await;
    seed.harness.attach_fanout(Arc::new(NoopFanout));
    drop(store);
    drop(seed);

    let reopened = empty_harness(&root);
    let store = reopened.store().clone();
    let real = scope_identity(&reopened, MAIN, Some("turn:real"));
    let mut legacy = real.clone();
    legacy.backend_id = "backend:harness".to_string();
    assert_eq!(
        store.history_boundary(&real).expect("real boundary"),
        (0, false)
    );
    assert_eq!(
        store.history_boundary(&legacy).expect("legacy boundary"),
        (0, false)
    );
    assert_eq!(
        read_task_branch(&store, SESSION, MAIN)
            .expect("branch")
            .guidance
            .len(),
        1
    );
    assert!(store
        .task_result_in_scope(SESSION, MAIN, "task:legacy", 1)
        .expect("exact")
        .is_some());
    drop(store);
    drop(reopened);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn clear_on_legacy_only_store_has_valid_coordinates_and_hides_true_legacy_result() {
    let root = temp_root("legacy-only-clear");
    let seed = seed_legacy_only(&root);
    let store = seed.harness.store().clone();
    let real = seed.real.clone();
    let legacy = seed.legacy.clone();
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
        .expect("raw open");
    let own_events: i64 = raw
        .query_row(
            "SELECT COUNT(*) FROM events WHERE session_id = ?1 \
               AND json_extract(envelope, '$.identity.backendId') = ?2",
            rusqlite::params![SESSION, real.backend_id],
            |row| row.get(0),
        )
        .expect("own event count");
    assert_eq!(
        own_events, 0,
        "the fixture really has no real-domain events"
    );

    assert!(read_task_branch(&store, SESSION, MAIN)
        .expect("branch")
        .guidance
        .iter()
        .any(|entry| entry.message.contains("LEGACY-GUIDANCE-SECRET")));
    assert_eq!(
        store
            .task_results_in_scope(SESSION, MAIN)
            .expect("results")
            .len(),
        1
    );
    assert!(store
        .task_result_in_scope(SESSION, MAIN, "task:legacy-index", 1)
        .expect("exact")
        .is_some_and(|row| row.summary.contains("LEGACY-INDEX-SECRET")));
    assert!(store
        .task_latest_result_in_scope(SESSION, MAIN, "task:legacy-index")
        .expect("latest")
        .is_some());
    assert_eq!(
        store
            .task_results_unaccepted_in_scope(SESSION, MAIN)
            .expect("unaccepted")
            .len(),
        1
    );

    let (mut client, server_task) = start_rpc(&seed.harness).await;
    let answer = client
        .call(
            "history.invalidate",
            json!({"identity": real.to_value(), "mode": "clear"}),
        )
        .await;
    assert!(
        answer.get("error").is_none(),
        "clear on a legacy-only store must compute a legal coordinate: {answer}"
    );
    assert_eq!(answer["result"]["kind"], "historyInvalidated", "{answer}");
    assert_eq!(answer["result"]["invalidated"], true, "{answer}");
    assert_eq!(
        answer["result"]["visibleThroughSequence"].as_u64(),
        Some(0),
        "{answer}"
    );
    assert!(
        answer["result"]["historyVersion"].as_u64().unwrap_or(0) > 0,
        "{answer}"
    );
    let (own_floor, own_deleted) = store.history_boundary(&real).expect("real boundary");
    assert_eq!(own_floor, 0);
    assert!(!own_deleted);
    let (legacy_floor, legacy_deleted) = store.history_boundary(&legacy).expect("legacy boundary");
    assert!(legacy_floor > 0, "the legacy lane domain has its boundary");
    assert!(!legacy_deleted);
    assert_legacy_surfaces_hidden(&store);
    assert!(
        store
            .task_results_unaccepted("turn:old")
            .expect("turn unaccepted")
            .is_empty(),
        "the cleared legacy result is not offered through the turn read"
    );
    let list = rpc_list(&mut client, &real).await;
    assert!(
        !list.to_string().contains("LEGACY-INDEX-SECRET"),
        "the cleared legacy result never reaches task.list: {list}"
    );

    drop(client);
    server_task.abort();
    let _ = server_task.await;
    seed.harness.attach_fanout(Arc::new(NoopFanout));
    drop(raw);
    drop(store);
    drop(seed);

    let reopened = empty_harness(&root);
    let store = reopened.store().clone();
    let mut legacy = scope_identity(&reopened, MAIN, Some("turn:old"));
    legacy.backend_id = "backend:harness".to_string();
    assert!(store.history_boundary(&legacy).expect("legacy boundary").0 > 0);
    assert_legacy_surfaces_hidden(&store);
    drop(store);
    drop(reopened);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn delete_on_legacy_only_store_commits_and_persists_after_reopen() {
    let root = temp_root("legacy-only-delete");
    let seed = seed_legacy_only(&root);
    let store = seed.harness.store().clone();
    let real = seed.real.clone();
    let legacy = seed.legacy.clone();

    let (mut client, server_task) = start_rpc(&seed.harness).await;
    let answer = client
        .call(
            "history.invalidate",
            json!({"identity": real.to_value(), "mode": "delete"}),
        )
        .await;
    assert!(
        answer.get("error").is_none(),
        "delete on a legacy-only store must commit a legal coordinate: {answer}"
    );
    assert_eq!(answer["result"]["invalidated"], true, "{answer}");
    assert_eq!(
        answer["result"]["visibleThroughSequence"].as_u64(),
        Some(0),
        "{answer}"
    );
    assert!(
        answer["result"]["historyVersion"].as_u64().unwrap_or(0) > 0,
        "{answer}"
    );
    assert!(store.history_boundary(&real).expect("real boundary").1);
    assert!(store.history_boundary(&legacy).expect("legacy boundary").1);
    assert!(store.current_history_head(&real).expect("head").is_none());
    assert_legacy_surfaces_hidden(&store);

    drop(client);
    server_task.abort();
    let _ = server_task.await;
    seed.harness.attach_fanout(Arc::new(NoopFanout));
    drop(store);
    drop(seed);

    let reopened = empty_harness(&root);
    let store = reopened.store().clone();
    let real = scope_identity(&reopened, MAIN, Some("turn:old"));
    let mut legacy = real.clone();
    legacy.backend_id = "backend:harness".to_string();
    assert!(store.history_boundary(&real).expect("real boundary").1);
    assert!(store.history_boundary(&legacy).expect("legacy boundary").1);
    assert!(store.current_history_head(&real).expect("head").is_none());
    assert_legacy_surfaces_hidden(&store);
    drop(store);
    drop(reopened);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn legacy_compatibility_does_not_clear_a_foreign_domain_with_real_history() {
    let root = temp_root("mixed-foreign");
    let harness = empty_harness(&root);
    let store = harness.store().clone();
    let real = scope_identity(&harness, MAIN, Some("turn:real"));
    store
        .record_turn_start(&real, "turn:real", None)
        .expect("turn recorded");
    let real_event = NewEvent::new(
        "event:real-start",
        Category::Branch,
        &real,
        json!({
            "kind": "background_started",
            "taskId": "bg-real",
            "revision": 1,
            "program": "probe",
        }),
    );
    let mut legacy = real.clone();
    legacy.backend_id = "backend:harness".to_string();
    let legacy_guidance = lane_guidance_event("event:legacy-guidance", &legacy, "turn:real");
    let mut mixed = real.clone();
    mixed.backend_id = "backend:mixed".to_string();
    let mixed_lane = NewEvent::new(
        "event:mixed-lane",
        Category::Branch,
        &mixed,
        json!({
            "kind": "background_started",
            "taskId": "bg-mixed",
            "revision": 1,
            "program": "probe",
        }),
    );
    let mixed_intent = NewEvent::new(
        "event:mixed-intent",
        Category::UserIntent,
        &mixed,
        json!({
            "submissionId": "submission:mixed",
            "acceptanceReceiptRef": "receipt:mixed",
            "intentKind": "user_message",
            "sourceKind": "cli",
            "payloadDigest": pet_kernel::canonical::payload_digest(&json!({"text": "mixed"}))
                .expect("digest"),
            "canonicalizationVersion": "g1-cjson-v1",
        }),
    );
    let written = store
        .append_events(vec![real_event, legacy_guidance, mixed_lane, mixed_intent])
        .expect("seed events");
    let tail = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    store
        .publish_through(SESSION, MAIN, tail)
        .expect("published");

    let (mut client, server_task) = start_rpc(&harness).await;
    let answer = client
        .call(
            "history.invalidate",
            json!({"identity": real.to_value(), "mode": "clear"}),
        )
        .await;
    assert!(answer.get("error").is_none(), "{answer}");
    assert!(store.history_boundary(&real).expect("real boundary").0 > 0);
    assert!(store.history_boundary(&legacy).expect("legacy boundary").0 > 0);
    assert_eq!(
        store.history_boundary(&mixed).expect("mixed boundary"),
        (0, false),
        "a foreign domain with real history is not a provable old lane domain"
    );
    assert!(
        store
            .branch_lane_events_in_lineage(SESSION, MAIN, &["background_started"])
            .expect("lane")
            .iter()
            .any(|event| event.event_id == "event:mixed-lane"),
        "the foreign domain's real-history events stay visible"
    );

    drop(client);
    server_task.abort();
    let _ = server_task.await;
    drop(store);
    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

/// V1: a legitimate second history domain is recognised by its ordinary (non-lane) events.
/// Once retention has aged that ordinary history away, leaving only an unconsumed lane fact,
/// the domain must still not be swept into another backend's `clear` as a legacy lane residue.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn retention_evicted_foreign_domain_is_not_cleared_as_legacy_lane() {
    let root = temp_root("retention-foreign");
    let harness = open_harness_with_retention(
        &root,
        Arc::new(ScriptedProvider::new(Script::new(vec![]))),
        10_000,
        60,
    );
    let store = harness.store().clone();
    let real = scope_identity(&harness, MAIN, Some("turn:real"));
    store
        .record_turn_start(&real, "turn:real", None)
        .expect("turn recorded");

    // The real domain owns a real history event, so the branch is a real coordinate for clear.
    let real_event = NewEvent::new(
        "event:real-start",
        Category::Branch,
        &real,
        json!({
            "kind": "background_started",
            "taskId": "bg-real",
            "revision": 1,
            "program": "probe",
        }),
    );

    // The mixed domain owns ordinary history (a UserIntent) plus one unconsumed lane fact.
    let mut mixed = real.clone();
    mixed.backend_id = "backend:mixed".to_string();
    let aged_at = format_rfc3339_millis(now_epoch_millis().saturating_sub(30 * 86_400 * 1000));
    let mut mixed_intent = NewEvent::new(
        "event:mixed-intent",
        Category::UserIntent,
        &mixed,
        json!({
            "submissionId": "submission:mixed",
            "acceptanceReceiptRef": "receipt:mixed",
            "intentKind": "user_message",
            "sourceKind": "cli",
            "payloadDigest": pet_kernel::canonical::payload_digest(&json!({"text": "mixed"}))
                .expect("digest"),
            "canonicalizationVersion": "g1-cjson-v1",
        }),
    );
    mixed_intent.recorded_at = aged_at;
    let mixed_lane = lane_guidance_event("event:mixed-guidance", &mixed, "turn:real");

    let written = store
        .append_events(vec![real_event, mixed_intent, mixed_lane])
        .expect("seed events");
    let tail = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    store
        .publish_through(SESSION, MAIN, tail)
        .expect("published");
    // Close the turn so retention is allowed to age its ordinary (non-lane) history.
    store
        .record_turn_terminal("turn:real", "completed", "event:turn-terminal")
        .expect("terminal");

    // Retention must evict the mixed domain's ordinary UserIntent and keep its unconsumed lane.
    let pruned = store.prune().expect("prune");
    assert!(
        pruned.pruned_rows >= 1,
        "retention pruned the aged ordinary intent"
    );
    let remaining: Vec<(String, String)> = store
        .read_all_events(SESSION, MAIN)
        .expect("events")
        .into_iter()
        .map(|event| (event.event_id, event.identity.backend_id))
        .collect();
    assert!(
        !remaining.iter().any(|(id, _)| id == "event:mixed-intent"),
        "the ordinary mixed UserIntent was evicted: {remaining:?}"
    );
    assert!(
        remaining.iter().any(|(id, _)| id == "event:mixed-guidance"),
        "the unconsumed mixed lane fact survived: {remaining:?}"
    );

    // Another backend's clear runs after the mixed domain is lane-only on disk.
    let (mut client, server_task) = start_rpc(&harness).await;
    let answer = client
        .call(
            "history.invalidate",
            json!({"identity": real.to_value(), "mode": "clear"}),
        )
        .await;
    assert!(answer.get("error").is_none(), "{answer}");

    // The legitimate second domain must not be swept in as a legacy lane residue.
    assert_eq!(
        store.history_boundary(&mixed).expect("mixed boundary"),
        (0, false),
        "a foreign domain whose ordinary history retention evicted is not a provable old lane domain"
    );
    assert!(
        store
            .branch_lane_events_in_lineage(SESSION, MAIN, &["task_guidance"])
            .expect("lane")
            .iter()
            .any(|event| event.event_id == "event:mixed-guidance"),
        "the surviving mixed lane fact stays visible after another backend's clear"
    );

    drop(client);
    server_task.abort();
    let _ = server_task.await;
    drop(store);
    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn clear_kill_driver() {
    if std::env::var(CLEAR_KILL_CHILD).is_err() {
        return;
    }
    let root = PathBuf::from(std::env::var(CLEAR_KILL_ROOT).expect("kill root"));
    let marker = PathBuf::from(std::env::var(CLEAR_KILL_MARKER).expect("kill marker"));
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()
        .expect("runtime");
    runtime.block_on(async move {
        let harness = empty_harness(&root);
        let real = scope_identity(&harness, MAIN, Some("turn:real"));
        let seam = pet_kernel::failpoint::arm(CLEAR_BEFORE_COMMIT_SEAM);
        let (mut client, _server_task) = start_rpc(&harness).await;
        tokio::spawn(async move {
            let _ = client
                .call(
                    "history.invalidate",
                    json!({"identity": real.to_value(), "mode": "clear"}),
                )
                .await;
        });
        if !seam.wait_hit(Duration::from_secs(60)) {
            let _ = std::fs::write(&marker, b"missed");
            std::process::exit(4);
        }
        let _ = std::fs::write(&marker, CLEAR_BEFORE_COMMIT_SEAM.as_bytes());
        loop {
            tokio::time::sleep(Duration::from_millis(50)).await;
        }
    });
}

#[test]
fn kill_before_clear_commit_leaves_neither_domain_committed() {
    if std::env::var(CLEAR_KILL_CHILD).is_ok() {
        return;
    }
    let root = temp_root("kill-clear");
    {
        let seed = seed_two_domains(&root);
        assert_eq!(
            read_task_branch(seed.harness.store(), SESSION, MAIN)
                .expect("branch")
                .guidance
                .len(),
            1
        );
        drop(seed);
    }
    let marker = root.join("crash-marker");
    let mut child = std::process::Command::new(std::env::current_exe().expect("test exe"))
        .arg("--exact")
        .arg("clear_kill_driver")
        .arg("--test-threads=1")
        .env(CLEAR_KILL_CHILD, "1")
        .env(CLEAR_KILL_ROOT, &root)
        .env(CLEAR_KILL_MARKER, &marker)
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null())
        .spawn()
        .expect("spawn clear kill child");
    let deadline = Instant::now() + Duration::from_secs(120);
    while Instant::now() < deadline {
        if marker.is_file() {
            break;
        }
        if let Some(status) = child.try_wait().expect("poll child") {
            let note = std::fs::read_to_string(&marker).unwrap_or_default();
            panic!("the child left before the clear commit seam ({status:?}), marker: {note:?}");
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    let reached = std::fs::read_to_string(&marker).unwrap_or_default();
    assert_eq!(
        reached, CLEAR_BEFORE_COMMIT_SEAM,
        "the child stopped at the clear commit seam; it reported {reached:?}"
    );
    child.kill().expect("kill child");
    let status = child.wait().expect("reap child");
    assert!(!status.success(), "the child ends in a kill: {status:?}");

    let harness = empty_harness(&root);
    let store = harness.store().clone();
    let real = scope_identity(&harness, MAIN, Some("turn:real"));
    let mut legacy = real.clone();
    legacy.backend_id = "backend:harness".to_string();
    assert_eq!(
        store.history_boundary(&real).expect("real boundary"),
        (0, false),
        "a kill before commit leaves no main-domain boundary"
    );
    assert_eq!(
        store.history_boundary(&legacy).expect("legacy boundary"),
        (0, false),
        "a kill before commit leaves no legacy compatibility boundary"
    );
    assert_eq!(
        read_task_branch(&store, SESSION, MAIN)
            .expect("branch")
            .guidance
            .len(),
        1,
        "legacy guidance survives a killed clear"
    );
    assert_eq!(
        store
            .task_results_in_scope(SESSION, MAIN)
            .expect("results")
            .len(),
        1,
        "legacy result survives a killed clear"
    );
    assert!(store
        .branch_lane_events_in_lineage(SESSION, MAIN, &["background_started"])
        .expect("real lane")
        .iter()
        .any(|event| event.event_id == "event:real-start"));
    drop(store);
    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}
