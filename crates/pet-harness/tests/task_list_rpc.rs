//! `task.list` against a real harness: two real children, one settled and one still running,
//! read over the wire by a client that never asked the model to look.
//!
//! The claim this file exists for is that the task tree a page draws does **not** depend on the
//! model having called `task.list` or `task.read` inside its turn. The model here only calls
//! `task.spawn` (twice, in one round); the rows the RPC answers come from the service's own
//! record of what it spawned.

use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::Category;
use pet_kernel::ports::Role;
use pet_kernel::ports::{
    BoxFut, FinishReason, ModelCapabilities, ModelLimits, Provider, ProviderOutcome,
    ProviderRequest, ProviderSink, ToolCallDraft, Usage,
};
use pet_kernel::{CancelToken, Identity};
use pet_loop::{NullDisplay, RefusingBroker, SharedSteering, TurnControl};

const PROFILE: &str = "profile:f0-task3";
const INSTANCE: &str = "instance:f0-task3";
const SESSION: &str = "session:f0-task3";
const BRANCH: &str = "branch:main";
const TURN: &str = "turn:f0-task3";

/// Routes by prompt content instead of by call order: two children run concurrently, so "the
/// second request is the first child's" would be a race.
struct RoutingProvider;

impl RoutingProvider {
    fn prompt(request: &ProviderRequest) -> String {
        request
            .messages
            .iter()
            .map(|message| message.text.as_str())
            .collect::<Vec<_>>()
            .join("\n")
    }
}

impl Provider for RoutingProvider {
    fn provider_id(&self) -> &str {
        "openai"
    }

    fn default_model_id(&self) -> &str {
        "scripted-model"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(ModelLimits {
            context_window: 131_072,
            max_output_tokens: 8_192,
        })
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        None
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        _sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, pet_kernel::ports::ProviderError>> {
        Box::pin(async move {
            let prompt = Self::prompt(&request);
            // A tool result is what makes this the parent's *second* round. Matching on the
            // spawn's own words would be a guess about a summary; the role is the fact.
            let answered_a_tool = request
                .messages
                .iter()
                .any(|message| message.role == Role::Tool);
            let (text, calls) = if prompt.contains("hold the turn open") {
                // The child that must still be running when the list is read.
                (
                    String::new(),
                    vec![ToolCallDraft {
                        call_index: 0,
                        tool_name: "test.sleep".to_string(),
                        arguments: json!({"ms": 30_000}),
                    }],
                )
            } else if prompt.contains("quick job") {
                ("the quick child finished".to_string(), Vec::new())
            } else if answered_a_tool {
                // The parent, after both spawn results came back.
                ("both children were started".to_string(), Vec::new())
            } else {
                // The parent's first round: two spawns, in one reply.
                (
                    String::new(),
                    vec![
                        ToolCallDraft {
                            call_index: 0,
                            tool_name: "task.spawn".to_string(),
                            arguments: json!({
                                "task": "hold the turn open until you are stopped",
                                "workspaceMode": "read_only",
                                "budget": {"modelRequests": 2},
                            }),
                        },
                        ToolCallDraft {
                            call_index: 1,
                            tool_name: "task.spawn".to_string(),
                            arguments: json!({
                                "task": "quick job",
                                "workspaceMode": "read_only",
                                "budget": {"modelRequests": 2},
                            }),
                        },
                    ],
                )
            };
            Ok(ProviderOutcome {
                finish_reason: if calls.is_empty() {
                    FinishReason::Stop
                } else {
                    FinishReason::ToolUse
                },
                usage: Usage {
                    cached_input_tokens: Some(4),
                    reasoning_tokens: Some(2),
                    ..Usage::reported(10, 5)
                },
                text,
                reasoning: String::new(),
                tool_calls: calls,
                attempts: 1,
            })
        })
    }
}

// ---------------------------------------------------------------------------
// the harness and its wire
// ---------------------------------------------------------------------------

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-f0-task3-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn identity(session: &str) -> Identity {
    Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        session,
        BRANCH,
    )
    .with_turn(TURN)
}

fn control() -> TurnControl {
    TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(RefusingBroker),
        steering: Arc::new(SharedSteering::new()),
    }
}

struct Client {
    stream: tokio::io::DuplexStream,
    buffer: Vec<u8>,
    next_id: u64,
}

impl Client {
    /// A client with no wire yet: the fixture opens the connection after the turn.
    fn pending() -> Client {
        let (_server_side, client_side) = tokio::io::duplex(1);
        Client::new(client_side)
    }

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

/// The harness, the client on its wire, and the temp root the fixture owns.
struct Fixture {
    root: PathBuf,
    harness: Arc<Harness>,
    client: Client,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

impl Fixture {
    async fn start(label: &str) -> Fixture {
        let root = temp_root(label);
        let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
        config.profile_id = PROFILE.to_string();
        config.instance_id = INSTANCE.to_string();
        config.instance_epoch = 1;
        config.loop_config.model_id = "scripted-model".to_string();
        config.loop_config.max_output_tokens = Some(512);
        config.loop_config.budget.max_model_requests = Some(6);
        // `test.sleep` is the probe that holds a child open; it exists only for tests.
        config.test_tools = true;
        let harness = Arc::new(
            Harness::open(config)
                .expect("the harness opens")
                .with_workflow(ApprovalPolicy::Allow)
                .with_provider(Arc::new(RoutingProvider)),
        );
        Fixture {
            root,
            harness,
            client: Client::pending(),
        }
    }

    /// Opens a connection and says hello. Called after the turn, so no display traffic of the
    /// running turn is queued on a socket nobody is reading.
    async fn connect(&mut self) {
        let server = self.harness.server();
        let (server_side, client_side) = tokio::io::duplex(256 * 1024);
        tokio::spawn(async move {
            let _ = pet_rpc::serve_stream(server, server_side).await;
        });
        self.client = Client::new(client_side);
        self.client.hello().await;
    }

    /// Starts the parent turn: the model spawns two children and answers. The turn has no
    /// `task.list` / `task.read` call in it — that is the point — and it is driven as a task so
    /// the rows can be read while it works, which is when a page draws them.
    fn start_parent_turn(&self) -> tokio::task::JoinHandle<pet_loop::TurnReport> {
        let harness = Arc::clone(&self.harness);
        tokio::spawn(async move {
            harness
                .run_once(
                    identity(SESSION),
                    "submission:f0-task3",
                    &json!({"text": "delegate both of these"}),
                    control(),
                )
                .await
                .expect("the parent turn runs")
        })
    }

    /// Waits until the service holds `want` children with the phases `expected`.
    async fn wait_for_children(&self, expected: &[&str]) {
        let deadline = Instant::now() + Duration::from_secs(30);
        loop {
            let phases: Vec<String> = self
                .harness
                .tasks()
                .list(TURN)
                .iter()
                .map(|child| child.phase.as_str().to_string())
                .collect();
            if phases == expected {
                return;
            }
            assert!(
                Instant::now() < deadline,
                "children never settled into {expected:?}: {phases:?}"
            );
            tokio::time::sleep(Duration::from_millis(20)).await;
        }
    }

    /// Every tool the parent turn called, in order.
    fn parent_tool_calls(&self) -> Vec<String> {
        self.harness
            .store()
            .read_events(SESSION, BRANCH, 1, 2_000)
            .expect("read events")
            .into_iter()
            .filter(|event| event.category == Category::ToolCall)
            .filter_map(|event| {
                event
                    .payload
                    .get("toolName")
                    .and_then(Value::as_str)
                    .map(str::to_string)
            })
            .collect()
    }

    async fn list(&mut self, session: &str) -> Value {
        let params = json!({"identity": identity(session).to_value()});
        self.client.call("task.list", params).await
    }
}

// ---------------------------------------------------------------------------
// tests
// ---------------------------------------------------------------------------

/// Two children, one settled and one still running: the RPC answers both, in spawn order, with
/// the phase and result revision the service holds — and the model never asked.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn the_task_list_answers_with_the_real_phases_even_when_the_model_never_asked() {
    let mut fixture = Fixture::start("list").await;
    let turn = fixture.start_parent_turn();
    // The sleeping child is still running and the quick one has settled: that is the state the
    // list has to describe.
    fixture.wait_for_children(&["running", "settled"]).await;
    fixture.connect().await;

    // The model only ever spawned. Nothing in this turn asked the service what its children
    // were doing, so every row below comes from the service's own record.
    let calls = fixture.parent_tool_calls();
    assert!(
        calls.iter().all(|name| name == "task.spawn"),
        "the parent turn never called list/read: {calls:?}"
    );
    assert_eq!(calls.len(), 2, "two spawns: {calls:?}");

    let answer = fixture.list(SESSION).await;
    assert!(answer.get("error").is_none(), "{answer}");
    let result = &answer["result"];
    assert_eq!(result["kind"], "taskList", "{answer}");
    assert_eq!(result["parentTurnId"], TURN, "{answer}");
    assert_eq!(
        result["workRequestLimit"],
        json!(6),
        "the ceiling this turn stated: {answer}"
    );
    assert_eq!(
        result["poolRequestLimit"],
        json!(7),
        "the pool's ceiling, stated apart from the work limit: {answer}"
    );
    assert_eq!(
        result["pendingChildren"],
        json!(1),
        "one child is still non-terminal; the settled one no longer counts: {answer}"
    );
    assert_eq!(
        result["queuedChildren"],
        json!(0),
        "no child is waiting for a slot: {answer}"
    );
    let reserved_sum: u64 = result["ledger"]["reservedByChild"]
        .as_object()
        .map(|map| map.values().filter_map(Value::as_u64).sum())
        .unwrap_or(0);
    assert_eq!(
        result["reservedRequestsTotal"],
        json!(reserved_sum),
        "the total reservation is the ledger's per-child sum, not a second accounting: {answer}"
    );

    let children = result["children"].as_array().expect("children");
    assert_eq!(children.len(), 2, "both children are listed: {answer}");
    let waiting = &children[0];
    let quick = &children[1];
    assert_eq!(
        waiting["phase"], "running",
        "the sleeping child is still running: {answer}"
    );
    assert!(
        waiting["result"].is_null(),
        "a running child has no result revision yet: {answer}"
    );
    assert!(
        waiting["lastProgress"]["note"]
            .as_str()
            .unwrap_or_default()
            .contains("sleep"),
        "the list carries the child's last step: {answer}"
    );
    assert_eq!(
        quick["phase"], "settled",
        "the quick child settled first: {answer}"
    );
    assert_eq!(
        quick["result"]["status"], "committed",
        "and it says how it settled: {answer}"
    );
    assert_eq!(
        quick["result"]["resultRevision"], 1,
        "the revision that settled it: {answer}"
    );
    assert!(
        quick["result"]["resultRevision"].as_u64().unwrap_or(0)
            > waiting["result"]
                .get("resultRevision")
                .and_then(Value::as_u64)
                .unwrap_or(0),
        "a settled child's revision is the one to read, in this order"
    );

    let expected =
        json!({"inputTokens":10,"cachedInputTokens":4,"outputTokens":5,"reasoningTokens":2});
    assert_eq!(quick["usage"], expected);
    assert_eq!(waiting.get("usage"), Some(&Value::Null));
    assert_eq!(waiting["usageUnavailableReason"], "not_settled");
    assert_eq!(result.get("childrenUsage"), Some(&Value::Null));
    for child in [quick, waiting] {
        let read = fixture
            .client
            .call(
                "task.read",
                json!({
                    "identity":identity(SESSION).to_value(), "taskId":child["taskId"]
                }),
            )
            .await;
        assert_eq!(read["result"].get("usage"), child.get("usage"), "{read}");
    }

    // Stop the sleeping child so the fixture leaves nothing running, and let the parent turn
    // deliver: a parent whose child is still working waits a bounded moment before its answer.
    let task_id = waiting["taskId"].as_str().expect("a task id").to_string();
    fixture
        .harness
        .tasks()
        .cancel_child(TURN, SESSION, &task_id, "test cleanup")
        .await
        .expect("the parent may stop its own child");
    tokio::time::timeout(Duration::from_secs(60), turn)
        .await
        .expect("the parent turn finished")
        .expect("the turn task");
}

/// The same list, asked by a **different session** naming the same turn: no rows, a refusal.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn another_session_naming_the_same_turn_reads_no_children() {
    let mut fixture = Fixture::start("other-session").await;
    let turn = fixture.start_parent_turn();
    fixture.wait_for_children(&["running", "settled"]).await;
    fixture.connect().await;

    let answer = fixture.list("session:not-the-parent").await;
    assert_eq!(
        answer["error"]["code"], -32042,
        "another session's children are not this caller's: {answer}"
    );
    assert_eq!(
        answer["error"]["data"]["reason"], "not_your_child",
        "{answer}"
    );

    let task_id = fixture.harness.tasks().list(TURN)[0].task_id.clone();
    fixture
        .harness
        .tasks()
        .cancel_child(TURN, SESSION, &task_id, "test cleanup")
        .await
        .expect("the parent may stop its own child");
    tokio::time::timeout(Duration::from_secs(60), turn)
        .await
        .expect("the parent turn finished")
        .expect("the turn task");
}

/// A caller that names no turn cannot be scoped at all: the protocol layer refuses it before the
/// backend is asked, so it never becomes "some turn's" list by accident.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_task_list_without_a_turn_is_refused() {
    let mut fixture = Fixture::start("no-turn").await;
    fixture.connect().await;
    let mut identity = identity(SESSION);
    identity.turn_id = None;
    let answer = fixture
        .client
        .call("task.list", json!({"identity": identity.to_value()}))
        .await;
    assert_eq!(answer["error"]["code"], -32602, "{answer}");
    assert_eq!(
        answer["error"]["data"]["reason"], "identity_turn_missing",
        "{answer}"
    );
}

// ---------------------------------------------------------------------------
// F3 Task 2: `task.resume` over a real wire
// ---------------------------------------------------------------------------

/// A child that is still running cannot be resumed, and the answer says so **as a refusal**
/// rather than as a harness fault.
///
/// This is the gap the method used to leave: `TaskService::resume_child` was already correct
/// and already pinned, but the method table stopped at `task.list|read|cancel`, so no client
/// could reach it at all (`-32601 method_not_found`). The continuation itself is exercised on a
/// role child in `fish_school_provider.rs`, where the row carries a complete execution snapshot;
/// here the claim is narrower and about this wire: the call is reachable, the refusal is
/// `-32602` with `data.reason=not_resumable`, and nothing was created.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn task_resume_refuses_the_running_child_with_a_reason_and_not_an_internal_error() {
    let mut fixture = Fixture::start("resume-refused").await;
    let turn = fixture.start_parent_turn();
    fixture.wait_for_children(&["running", "settled"]).await;
    fixture.connect().await;

    let children = fixture.harness.tasks().list(TURN);
    let sleeping = children[0].task_id.clone();

    let refused = fixture
        .client
        .call(
            "task.resume",
            json!({
                "identity": identity(SESSION).to_value(),
                "taskId": sleeping,
                "prompt": "顺便也把这条做了",
            }),
        )
        .await;
    assert_eq!(
        refused["error"]["code"], -32602,
        "a child that cannot be continued is a refused call, not an internal error: {refused}"
    );
    assert_eq!(
        refused["error"]["data"]["reason"], "not_resumable",
        "{refused}"
    );
    assert_eq!(
        refused["error"]["data"]["taskId"],
        sleeping.as_str(),
        "the refusal names the child it is about: {refused}"
    );
    assert!(
        refused["error"]["message"]
            .as_str()
            .is_some_and(|text| text.contains("running")),
        "the sentence says why: {refused}"
    );
    assert_eq!(
        fixture.harness.tasks().list(TURN).len(),
        2,
        "a refused resume creates nothing"
    );

    // A caller that is not the parent turn is a scope refusal (`-32042`), the same rule `read`
    // and `cancel` follow: that is a claim about who is asking, not a fact about the child.
    let stranger = fixture
        .client
        .call(
            "task.resume",
            json!({
                "identity": identity("session:not-the-parent").to_value(),
                "taskId": sleeping,
                "prompt": "继续",
            }),
        )
        .await;
    assert_eq!(stranger["error"]["code"], -32042, "{stranger}");
    assert_eq!(stranger["error"]["data"]["reason"], "not_your_child");

    // Leave nothing running: stop the sleeping child and await the turn.
    fixture
        .harness
        .tasks()
        .cancel_child(TURN, SESSION, &sleeping, "test cleanup")
        .await
        .expect("the parent may stop its own child");
    tokio::time::timeout(Duration::from_secs(60), turn)
        .await
        .expect("the parent turn finished")
        .expect("the turn task");
}
