//! F0 task 1: the parent's own model requests are charged to the same pool its children
//! reserve from, and a finished turn stops holding that pool.
//!
//! The pool already existed, and every child request went through `BudgetedProvider`; the
//! parent's own dispatch did not. So a turn with a `maxModelRequests` of 2 could make its two
//! requests *and* hand a child a pool of two more, and the total — 4 — was twice the ceiling
//! the user stated. The number the pool reported was true and the number the turn spent was
//! not the same number.
//!
//! These tests use a loopback endpoint rather than a scripted provider on purpose: the claim
//! is about **requests that actually left the process**. A counter inside a double would
//! agree with itself whether or not the wire saw the request, and the failure this fixes is
//! exactly a ledger that agreed with itself while the endpoint was asked for more.
//!
//! What is asserted, one sentence per test:
//!
//! * a parent's two work requests and a child's one request are three charges in one pool,
//!   three requests on the wire, and the pool is then empty — so the wrap-up the loop would
//!   like to make is refused before it is sent, and refusal is not a model call;
//! * the wrap-up the loop *is* allowed to make is charged like any other request;
//! * an exhausted pool stops the parent's next request from being sent, refuses a new child,
//!   and never reports the turn as finished;
//! * a turn that ended with a child still running keeps its pool for that child, and drops it
//!   when the last child settles — so a long run of turns holds nothing;
//! * the projection states the work ceiling and the pool ceiling apart;
//! * the parent's declared scope is what a child may be handed, through the assembly the
//!   product actually builds.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, OnceLock};

use serde_json::{json, Value};

use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;

use pet_harness::tasks::{
    fold as fold_tasks, ChangedPath, ChildRunContext, ChildRunOutcome, ChildRunner, ParentPhase,
    ParentScope, ResultKind, SpawnRequest, TaskBudget, TaskConfig, TaskEventKind, TaskService,
    VerificationState, WorkspaceMode,
};
use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::TerminalState;
use pet_kernel::ports::BoxFut;
use pet_kernel::ports::ModelLimits;
use pet_kernel::{CancelToken, Identity};
use pet_loop::{NullDisplay, RefusingBroker, SharedSteering, TurnControl};
use pet_permission::PolicyConfig;
use pet_providers::openai::{OpenAiCompatConfig, OpenAiCompatProvider};

/// Blocks until the child of `turn` has written its result row, so the parent's
/// answer request always sees the result the way T2 folds it.
fn wait_until_child_result_recorded(slot: &OnceLock<pet_store::Store>, turn: &str) {
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(20);
    loop {
        if slot
            .get()
            .and_then(|store| store.task_results(turn).ok())
            .is_some_and(|rows| !rows.is_empty())
        {
            return;
        }
        assert!(
            std::time::Instant::now() < deadline,
            "no child result row for {turn}"
        );
        std::thread::sleep(std::time::Duration::from_millis(5));
    }
}

fn pool_detail_count(detail: &str, label: &str) -> u64 {
    let marker = format!("{label} ");
    let start = detail
        .find(&marker)
        .map(|index| index + marker.len())
        .unwrap_or_else(|| panic!("missing `{label}` count in {detail}"));
    let digits: String = detail[start..]
        .chars()
        .take_while(char::is_ascii_digit)
        .collect();
    digits
        .parse()
        .unwrap_or_else(|error| panic!("invalid `{label}` count in {detail}: {error}"))
}

// ---------------------------------------------------------------------------
// the loopback endpoint: every request that leaves the process is counted here
// ---------------------------------------------------------------------------

/// Chooses the reply for one request, from the request's own body. Routing by content
/// rather than by index is what makes a parent and a child on the same endpoint
/// deterministic: the two are concurrent, so "request 2 is the parent's" is a race.
type Handler = Arc<dyn Fn(&Value) -> String + Send + Sync>;

struct Endpoint {
    base_url: String,
    seen: Arc<AtomicUsize>,
    bodies: Arc<std::sync::Mutex<Vec<Value>>>,
}

impl Endpoint {
    async fn start(handler: Handler) -> Endpoint {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("local address");
        let seen = Arc::new(AtomicUsize::new(0));
        let counter = Arc::clone(&seen);
        let bodies: Arc<std::sync::Mutex<Vec<Value>>> = Arc::new(std::sync::Mutex::new(Vec::new()));
        let recorded = Arc::clone(&bodies);
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                counter.fetch_add(1, Ordering::SeqCst);
                let recorded = Arc::clone(&recorded);
                let handler = Arc::clone(&handler);
                tokio::spawn(async move {
                    let Some((stream, raw)) = read_request(stream).await else {
                        return;
                    };
                    let body: Value = serde_json::from_str(&raw).unwrap_or_else(|error| {
                        panic!("the request body is not JSON ({error}): {raw}")
                    });
                    recorded.lock().expect("bodies").push(body.clone());
                    // A gated handler parks this request on purpose; `block_in_place` lets the
                    // scheduler keep serving the rest of the test instead of losing a worker
                    // to the wait.
                    let reply = tokio::task::block_in_place(|| handler(&body));
                    respond(stream, &reply).await;
                });
            }
        });
        Endpoint {
            base_url: format!("http://{address}"),
            seen,
            bodies,
        }
    }

    /// What the wire actually carried — the fact the ledger is compared with.
    fn requests(&self) -> usize {
        self.seen.load(Ordering::SeqCst)
    }

    fn bodies(&self) -> Vec<Value> {
        self.bodies.lock().expect("bodies").clone()
    }

    fn provider(&self) -> Arc<OpenAiCompatProvider> {
        let limits = ModelLimits {
            context_window: 131_072,
            max_output_tokens: 8_192,
        };
        let config = OpenAiCompatConfig::new(&self.base_url, "loopback-model", limits);
        Arc::new(
            OpenAiCompatProvider::with_key(config, "sk-test-not-a-real-key").expect("provider"),
        )
    }
}

fn sse(value: &Value) -> String {
    format!("data: {value}\n\n")
}

/// One complete tool call on the wire, plus the terminator.
fn tool_call_body(wire_name: &str, arguments: &Value) -> String {
    let call = json!({
        "id": "chatcmpl-call",
        "object": "chat.completion.chunk",
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "tool_calls": [{
                "index": 0,
                "id": "call_f0",
                "type": "function",
                "function": {"name": wire_name, "arguments": arguments.to_string()},
            }]},
        }],
    });
    let finish = json!({
        "id": "chatcmpl-call",
        "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    });
    let mut body = sse(&call);
    body.push_str(&sse(&finish));
    body.push_str("data: [DONE]\n\n");
    body
}

fn final_text_body(text: &str) -> String {
    let chunk = json!({
        "id": "chatcmpl-done",
        "object": "chat.completion.chunk",
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
    });
    let mut body = sse(&chunk);
    body.push_str("data: [DONE]\n\n");
    body
}

async fn read_request(
    mut stream: tokio::net::TcpStream,
) -> Option<(tokio::net::TcpStream, String)> {
    let mut buffer = Vec::new();
    let mut chunk = [0u8; 4_096];
    let head_end = loop {
        match stream.read(&mut chunk).await {
            Ok(0) | Err(_) => return None,
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
        if let Some(at) = buffer.windows(4).position(|window| window == b"\r\n\r\n") {
            break at + 4;
        }
        if buffer.len() > 1024 * 1024 {
            return None;
        }
    };
    let head = String::from_utf8_lossy(&buffer[..head_end]).to_ascii_lowercase();
    let declared: usize = head
        .lines()
        .find_map(|line| line.strip_prefix("content-length:"))
        .and_then(|value| value.trim().parse().ok())
        .unwrap_or(0);
    while buffer.len() < head_end + declared {
        match stream.read(&mut chunk).await {
            Ok(0) | Err(_) => break,
            Ok(read) => buffer.extend_from_slice(&chunk[..read]),
        }
    }
    let raw = String::from_utf8_lossy(&buffer[head_end..]).to_string();
    Some((stream, raw))
}

async fn respond(mut stream: tokio::net::TcpStream, body: &str) {
    let response = if body.starts_with("HTTP/1.1 ") {
        body.to_owned()
    } else {
        format!(
            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\n\
         Connection: close\r\n\r\n{body}",
            body.len()
        )
    };
    let _ = stream.write_all(response.as_bytes()).await;
    let _ = stream.flush().await;
    let _ = stream.shutdown().await;
}

// ---------------------------------------------------------------------------
// reading one request the way the assertions need it
// ---------------------------------------------------------------------------

/// The names offered to this request. Discovered from the wire rather than typed: a tool
/// renamed on the wire should fail here as "not offered", not as a mysteriously inert test.
fn offered_tools(body: &Value) -> Vec<String> {
    body["tools"]
        .as_array()
        .map(|tools| {
            tools
                .iter()
                .filter_map(|tool| {
                    tool["function"]["name"]
                        .as_str()
                        .or_else(|| tool["name"].as_str())
                        .map(str::to_string)
                })
                .collect()
        })
        .unwrap_or_default()
}

fn wire_name_for(body: &Value, needle: &str) -> String {
    let offered = offered_tools(body);
    offered
        .iter()
        .find(|name| name.contains(needle))
        .unwrap_or_else(|| panic!("no tool named *{needle}* is offered: {offered:?}"))
        .clone()
}

/// Whether this request carries the parent's scheduling task tools. A child now has
/// `task.respond`, so "any task-named tool" is no longer the parent/child boundary.
fn offers_tasks(body: &Value) -> bool {
    offered_tools(body)
        .iter()
        .any(|name| name.contains("task") && !name.contains("respond"))
}

fn tool_results(body: &Value) -> Vec<String> {
    body["messages"]
        .as_array()
        .map(|messages| {
            messages
                .iter()
                .filter(|message| message["role"] == "tool")
                .filter_map(|message| message["content"].as_str().map(str::to_string))
                .collect()
        })
        .unwrap_or_default()
}

// ---------------------------------------------------------------------------
// the harness
// ---------------------------------------------------------------------------

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-f0-task1-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn config(root: &Path, max_model_requests: u64) -> HarnessConfig {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = "profile:f0-task1".to_string();
    config.instance_id = "instance:f0-task1".to_string();
    config.instance_epoch = 1;
    config.loop_config.model_id = "loopback-model".to_string();
    config.loop_config.provider_id = "openai".to_string();
    config.loop_config.max_output_tokens = Some(512);
    config.loop_config.budget.max_model_requests = Some(max_model_requests);
    config.loop_config.budget.max_wall_clock_ms = 120_000;
    config.loop_config.wall_clock_explicit = true;
    config.policy =
        PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&root.join("workspace")), 1);
    config
}

fn control() -> TurnControl {
    TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(RefusingBroker),
        steering: Arc::new(SharedSteering::new()),
    }
}

fn identity(turn: &str) -> Identity {
    Identity::new(
        "profile:f0-task1",
        "instance:f0-task1",
        1,
        "backend:local-harness",
        "session:f0-task1",
        "branch:main",
    )
    .with_turn(turn)
}

/// A one-way latch an endpoint handler can wait on, so a test can look at the turn's state
/// while one request is still in flight.
struct Gate {
    open: std::sync::Mutex<bool>,
    parked: AtomicBool,
}

impl Gate {
    fn new() -> Gate {
        Gate {
            open: std::sync::Mutex::new(false),
            parked: AtomicBool::new(false),
        }
    }

    /// Blocks the calling endpoint task until [`Gate::release`], or `seconds` at most: a gate
    /// that is never released must not turn a failing assertion into a hung suite.
    fn wait(&self, seconds: u64) {
        self.parked.store(true, Ordering::SeqCst);
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(seconds);
        while std::time::Instant::now() < deadline {
            if *self.open.lock().expect("gate") {
                return;
            }
            std::thread::sleep(std::time::Duration::from_millis(10));
        }
    }

    /// True once a request is waiting at the gate. The charge for that request has already
    /// landed (it is taken before dispatch), so this is the instant the pool can be read
    /// without a race.
    async fn wait_until_parked(&self, seconds: u64) -> bool {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(seconds);
        while std::time::Instant::now() < deadline {
            if self.parked.load(Ordering::SeqCst) {
                return true;
            }
            tokio::time::sleep(std::time::Duration::from_millis(10)).await;
        }
        false
    }

    fn release(&self) {
        *self.open.lock().expect("gate") = true;
    }
}

fn enable_detached_children(harness: &Harness) {
    use pet_harness::config_service::{ConfigService, LiveState, PatchReply, PatchRequest};

    let reply = ConfigService::new(harness.store().clone())
        .patch(
            PatchRequest {
                namespace: ConfigService::CONNECTIONS.to_string(),
                expected_revision: None,
                patch: json!({"connections": [], "fishSchool": {"enabled": true, "roles": []}}),
                mutation_id: "mutation:enable-school".to_string(),
            },
            &LiveState::idle(),
        )
        .expect("the fixture authorizes detached work");
    assert!(matches!(reply, PatchReply::Committed(_)));
}

fn find_budget_row(harness: &Harness, turn: &str) -> Option<Value> {
    harness
        .store()
        .audit_log(500)
        .expect("audit log")
        .into_iter()
        .find(|row| row.kind == "task_budget" && row.detail["turnId"] == turn)
        .map(|row| row.detail)
}

fn budget_row(harness: &Harness, turn: &str) -> Value {
    find_budget_row(harness, turn).unwrap_or_else(|| panic!("no task_budget row for {turn}"))
}

/// A child can become terminal before its pool is removed; the audit row is written after both.
async fn wait_for_budget_row(harness: &Harness, turn: &str) -> Value {
    use std::time::Duration;

    let mut poll = tokio::time::interval(Duration::from_millis(20));
    tokio::time::timeout(Duration::from_secs(30), async {
        loop {
            poll.tick().await;
            if let Some(row) = find_budget_row(harness, turn) {
                return row;
            }
        }
    })
    .await
    .unwrap_or_else(|_| {
        panic!(
            "no task_budget row for {turn}; held={:?}, children={:?}",
            harness.tasks().held_turns(),
            harness.tasks().list(turn)
        )
    })
}

// ---------------------------------------------------------------------------
// fixtures for the task history (F0 task 2)
// ---------------------------------------------------------------------------

/// Polls the turn's task history until a child has a result line, then returns the history.
///
/// The history lives in the service while the parent turn is alive, and the last child's
/// settlement is what makes the turn reclaimable — so the tests below park the parent's final
/// answer at the endpoint and read the history in that window, instead of racing the reclaim.
async fn wait_for_child_result(
    harness: &Harness,
    turn: &str,
) -> Vec<pet_harness::tasks::TaskEvent> {
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(30);
    while std::time::Instant::now() < deadline {
        let events = harness.tasks().events(turn);
        if events
            .iter()
            .any(|event| event.kind == TaskEventKind::Result)
        {
            return events;
        }
        tokio::time::sleep(std::time::Duration::from_millis(20)).await;
    }
    panic!(
        "no child ever reported a result on {turn}: {:?}",
        harness.tasks().events(turn)
    );
}

fn notes_of(events: &[pet_harness::tasks::TaskEvent], kind: TaskEventKind) -> Vec<String> {
    events
        .iter()
        .filter(|event| event.kind == kind)
        .map(|event| event.note.clone().unwrap_or_default())
        .collect()
}

/// Waits until its token is tripped and then reports the stop: a child that never does any
/// work, which is what "cancelled before it started" means.
struct WaitingRunner;

impl ChildRunner for WaitingRunner {
    fn run(&self, _ctx: ChildRunContext, cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async move {
            let deadline = std::time::Instant::now() + std::time::Duration::from_secs(60);
            while !cancel.is_cancelled() {
                if std::time::Instant::now() > deadline {
                    return ChildRunOutcome::failed("nobody ever cancelled this child");
                }
                tokio::time::sleep(std::time::Duration::from_millis(5)).await;
            }
            ChildRunOutcome::cancelled("stopped before it started anything")
        })
    }
}

/// Writes one file into its own workspace and reports it as a committed change — a real
/// merge input, with no provider in the way.
struct FileWritingChild;

impl ChildRunner for FileWritingChild {
    fn run(&self, ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async move {
            let path = ctx.workspace_root.join("same.txt");
            if let Err(error) = std::fs::write(&path, ctx.instruction.as_bytes()) {
                return ChildRunOutcome::failed(format!("the child could not write: {error}"));
            }
            ChildRunOutcome {
                kind: ResultKind::Committed,
                summary: ctx.instruction.clone(),
                changed_paths: vec![ChangedPath::modified(
                    "same.txt",
                    ctx.base.get("same.txt").cloned().unwrap_or_default(),
                    pet_kernel::canonical::sha256_digest(ctx.instruction.as_bytes()),
                )],
                artifact_refs: Vec::new(),
                verification_state: VerificationState::Unverified,
            }
        })
    }
}

fn spawn_request(task: &str, mode: WorkspaceMode) -> SpawnRequest {
    SpawnRequest {
        task: task.to_string(),
        workspace_mode: mode,
        allowed_paths: Vec::new(),
        budget: TaskBudget::requests(2),
        deadline_ms: None,
        role_id: None,
        detach: false,
        origin: Default::default(),
    }
}

fn child_identity(turn: &str) -> Identity {
    Identity::new(
        "profile:f0-task1",
        "instance:f0-task1",
        1,
        "backend:local-harness",
        "session:parent",
        "branch:parent",
    )
    .with_turn(turn)
}

// ---------------------------------------------------------------------------
// ① one pool, three requests: two from the parent, one from the child
// ---------------------------------------------------------------------------

/// The parent makes its two work requests, the child it spawned makes one, and the pool the
/// turn can spend is then empty — so the wrap-up the loop would allow is refused **before**
/// it is sent. Three charges, three requests on the wire, and the two numbers agree.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn parent_and_child_spend_one_shared_request_budget() {
    let root = temp_root("shared");
    std::fs::write(root.join("workspace").join("notes.txt"), "the note").expect("seed the note");
    let endpoint = Endpoint::start(Arc::new(|body: &Value| {
        if offered_tools(body).is_empty() {
            // The turn's one tool-less wrap-up request after the pool refused more work.
            return final_text_body("handing back what I have");
        }
        if !offers_tasks(body) {
            // The child: its table has no `task.*`, which is how a request that belongs to a
            // child is recognised here at all.
            return final_text_body("I read the note.");
        }
        let results = tool_results(body);
        if results.iter().any(|result| result.contains("taskId")) {
            // The parent, after the spawn came back: one more piece of work.
            return tool_call_body(&wire_name_for(body, "read"), &json!({"path": "notes.txt"}));
        }
        tool_call_body(
            &wire_name_for(body, "spawn"),
            &json!({
                "task": "read notes.txt and say what it holds",
                "workspaceMode": "read_only",
                "detach": true,
                "budget": {"modelRequests": 1},
            }),
        )
    }))
    .await;
    let harness = Arc::new(
        Harness::open(config(&root, 3))
            .expect("the harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(endpoint.provider()),
    );
    enable_detached_children(&harness);
    let report = harness
        .run_once(
            identity("turn:f0-shared"),
            "submission:f0-shared",
            &json!({"text": "delegate the reading, then read the note yourself"}),
            control(),
        )
        .await
        .expect("the turn runs");

    let budget = wait_for_budget_row(&harness, "turn:f0-shared").await;

    // The turn is over and nothing of it is running, so its state is gone — and the numbers
    // it spent are in the record, not in a pool this process keeps for ever.
    assert_eq!(
        harness.tasks().held_turn_count(),
        0,
        "a finished turn with no running child holds nothing: {:?}",
        harness.tasks().held_turns()
    );
    assert!(
        harness.tasks().ledger("turn:f0-shared").is_none(),
        "the pool is reclaimed with the turn"
    );
    assert_eq!(
        budget["parentSpent"],
        json!(3),
        "the parent's two work requests and its one wrap-up are charged to the shared pool: {budget}"
    );
    assert_eq!(
        budget["parentWrapUp"],
        json!(true),
        "the wrap-up came out of the pool's one wrap-up slot: {budget}"
    );
    assert_eq!(
        budget["spentByChild"]
            .as_object()
            .and_then(|by_child| by_child.values().next().cloned()),
        Some(json!(1)),
        "the child spent one request: {budget}"
    );
    assert_eq!(
        budget["spentByChild"]
            .as_object()
            .map(|by_child| by_child.len()),
        Some(1),
        "one child, one charge: {budget}"
    );
    assert_eq!(
        budget["spent"],
        json!(4),
        "two parent work requests, one child request and one wrap-up: {budget}"
    );
    assert_eq!(
        budget["workRequestLimit"],
        json!(3),
        "the ceiling the caller stated: {budget}"
    );
    assert_eq!(
        budget["poolRequestLimit"],
        json!(4),
        "3 work requests + the one wrap-up, not a second budget: {budget}"
    );
    assert_eq!(
        budget["available"],
        json!(0),
        "the parent and its child spent the whole pool: {budget}"
    );

    // The wire is the authority: two parent work requests, one child request and the one
    // tool-less wrap-up the pool allows.
    assert_eq!(
        endpoint.requests(),
        4,
        "every charge is one request, and no request escaped the pool"
    );
    assert_eq!(
        budget["spent"],
        json!(endpoint.requests()),
        "the ledger and the wire count the same requests"
    );

    // Ordinary work would have been the parent's third work request; the pool refused it
    // before it was sent, so it is not a model call. The only request that followed is the
    // single tool-less wrap-up the pool reserves for delivery.
    assert_eq!(
        report.model_calls, 3,
        "two work requests and the wrap-up; the refused work is not one of them ({:?})",
        report.reason_codes
    );
    // ... and the refusal is not silent: the record still names the pool as the reason.
    let refusal = format!("{:?}", report.reason_codes);
    assert!(
        refusal.contains("parent budget") || refusal.contains("budget_user_limit"),
        "the refused work is on the record: {refusal}"
    );
    let bodies = endpoint.bodies();
    let tool_less = bodies
        .iter()
        .filter(|body| offered_tools(body).is_empty())
        .count();
    assert_eq!(
        tool_less,
        1,
        "exactly one tool-less wrap-up request reached the endpoint: {:?}",
        bodies
            .iter()
            .map(|body| offered_tools(body).len())
            .collect::<Vec<_>>()
    );
    assert_eq!(
        report.answer, "handing back what I have",
        "the wrap-up produced the turn's draft answer"
    );
    assert!(
        report
            .reason_codes
            .iter()
            .any(|code| code.code == "budget_user_limit"),
        "an explicit request ceiling exhausted through the shared pool is the budget terminal: {:?}",
        report.reason_codes
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::BudgetExhausted,
        "{:?}",
        report.reason_codes
    );
    let terminal = report.terminal_event.payload.clone();
    let snapshot_ref = terminal
        .get("budgetSnapshotRef")
        .filter(|value| !value.is_null())
        .expect("a pool refusal under an explicit request ceiling writes a budget snapshot");
    let digest = snapshot_ref["digest"].as_str().expect("snapshot digest");
    let snapshot: Value =
        serde_json::from_slice(&harness.store().get_blob(digest).expect("snapshot blob"))
            .expect("snapshot JSON");
    let measurement = &snapshot["budgetMeasurement"];
    assert_eq!(measurement["trigger"]["code"], json!("budget_user_limit"));
    assert_eq!(measurement["trigger"]["dimension"], json!("model_requests"));
    assert_eq!(measurement["trigger"]["observed"], json!(3));
    assert_eq!(measurement["trigger"]["limit"], json!(3));
    assert_eq!(measurement["measured"]["modelRequests"]["used"], json!(3));
    assert_eq!(measurement["measured"]["modelRequests"]["budget"], json!(3));
    let detail = measurement["trigger"]["detail"]
        .as_str()
        .unwrap_or_default();
    assert!(detail.contains("parent 2"), "{detail}");
    // The child may settle its single request before or after this refusal snapshot is
    // assembled: either it charged it (spent 1) or the same unit is still held (reserved 1).
    assert!(
        matches!(
            (
                pool_detail_count(detail, "children spent"),
                pool_detail_count(detail, "children reserved")
            ),
            (1, 0) | (0, 1)
        ),
        "the child's request is part of the shared pool reading: {detail}"
    );
    assert!(detail.contains("wrap-up slot unused"), "{detail}");
}

/// A turn with no explicit budget has an unbounded pool: nothing about a default turn may
/// turn a shared-pool reading into a budget terminal or a hidden request ceiling.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_unbounded_default_pool_never_creates_a_budget_terminal() {
    let root = temp_root("unbounded-default");
    std::fs::write(root.join("workspace").join("notes.txt"), "the note").expect("seed the note");
    let endpoint = Endpoint::start(Arc::new(|body: &Value| {
        if !offers_tasks(body) {
            return final_text_body("I read the note.");
        }
        if tool_results(body).is_empty() {
            return tool_call_body(
                &wire_name_for(body, "spawn"),
                &json!({
                    "task": "read notes.txt",
                    "workspaceMode": "read_only",
                    "detach": true,
                    "budget": {"modelRequests": 1},
                }),
            );
        }
        final_text_body("done delegating")
    }))
    .await;
    let mut cfg = config(&root, 3);
    cfg.loop_config.budget.max_model_requests = None;
    cfg.loop_config.request_limit_explicit = false;
    cfg.loop_config.wall_clock_explicit = false;
    let harness = Arc::new(
        Harness::open(cfg)
            .expect("the harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(endpoint.provider()),
    );
    enable_detached_children(&harness);
    let turn = "turn:default-unbounded";
    let report = harness
        .run_once(
            identity(turn),
            "submission:default-unbounded",
            &json!({"text": "delegate the reading"}),
            control(),
        )
        .await
        .expect("the turn runs");
    assert_ne!(report.terminal_state, TerminalState::BudgetExhausted);
    assert!(
        report
            .reason_codes
            .iter()
            .all(|code| !code.code.starts_with("budget_")),
        "no budget gate fired on a turn with no explicit budget: {:?}",
        report.reason_codes
    );
    assert!(
        report
            .terminal_event
            .payload
            .get("budgetSnapshotRef")
            .is_none_or(Value::is_null),
        "an unbounded default turn has no budget snapshot: {}",
        report.terminal_event.payload
    );
    let budget = wait_for_budget_row(&harness, turn).await;
    assert_eq!(budget["budgetMode"], json!("unbounded"), "{budget}");
    assert_eq!(budget["workRequestLimit"], Value::Null, "{budget}");
    assert_eq!(budget["poolRequestLimit"], Value::Null, "{budget}");
    assert_eq!(budget["available"], Value::Null, "{budget}");
    drop(harness);
    let _ = std::fs::remove_dir_all(root);
}

/// An explicit request ceiling exhausted through the shared pool lands `budget_exhausted`
/// with a snapshot, so the spent round is eligible for the normal one-time top-up and the
/// next round really gets requests again.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_pool_budget_stop_can_be_topped_up_for_the_next_round() {
    let root = temp_root("pool-top-up");
    let endpoint =
        Endpoint::start(Arc::new(|_| final_text_body("the topped-up round worked"))).await;
    let harness = Harness::open(config(&root, 2))
        .expect("the harness opens")
        .with_provider(endpoint.provider());
    let stopped_turn = "turn:pool-top-up-1";
    let pool = harness
        .tasks()
        .begin_turn(stopped_turn, root.join("workspace"), Some(2))
        .unwrap();
    assert_eq!(pool.lock().unwrap().reserve("task:held", 2).unwrap(), 2);
    let first = harness
        .run_once(
            identity(stopped_turn),
            "submission:pool-top-up-1",
            &json!({"text": "do the work"}),
            control(),
        )
        .await
        .expect("the first round settles");
    assert_eq!(first.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(first.reason_codes[0].code, "budget_user_limit");
    assert!(first
        .terminal_event
        .payload
        .get("budgetSnapshotRef")
        .is_some_and(|value| !value.is_null()));

    let second = harness
        .run_once(
            identity("turn:pool-top-up-2"),
            "submission:pool-top-up-2",
            &json!({
                "text": "continue after the top-up",
                "budgetTopUp": {
                    "stoppedTurnId": stopped_turn,
                    "requestedBy": "user",
                    "requests": 1,
                    "wallClockMs": 1000,
                },
            }),
            control(),
        )
        .await
        .expect("the topped-up round runs");
    assert_ne!(second.terminal_state, TerminalState::BudgetExhausted);
    assert_eq!(second.model_calls, 1);
    assert_eq!(second.answer, "the topped-up round worked");
    assert_eq!(endpoint.requests(), 1);
    drop(harness);
    let _ = std::fs::remove_dir_all(root);
}

// ---------------------------------------------------------------------------
// ② the wrap-up is charged like any other request
// ---------------------------------------------------------------------------

/// A turn that reaches its stated cap may make exactly one further request, with the tools
/// withheld, so the person gets the words. That request is a real request: it is charged.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_wrap_up_request_is_charged_to_the_same_pool() {
    let root = temp_root("wrap-up");
    std::fs::write(root.join("workspace").join("notes.txt"), "the note").expect("seed the note");
    let endpoint = Endpoint::start(Arc::new(|body: &Value| {
        if offered_tools(body).is_empty() {
            return final_text_body("handing back what I have");
        }
        tool_call_body(&wire_name_for(body, "read"), &json!({"path": "notes.txt"}))
    }))
    .await;
    let harness = Arc::new(
        Harness::open(config(&root, 1))
            .expect("the harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(endpoint.provider()),
    );
    let report = harness
        .run_once(
            identity("turn:f0-wrapup"),
            "submission:f0-wrapup",
            &json!({"text": "read the note"}),
            control(),
        )
        .await
        .expect("the turn runs");

    // One work request, then the wrap-up the ceiling allows: two requests on the wire, and
    // the store counts the same two.
    assert_eq!(
        endpoint.requests(),
        2,
        "the work request and the wrap-up ({:?})",
        report.reason_codes
    );
    assert_eq!(report.model_calls, 2, "both are requests the turn made");

    // A turn with no children is reclaimed as soon as it ends, so its accounting is read
    // from the record it left behind rather than from a pool kept for ever.
    assert_eq!(
        harness.tasks().held_turn_count(),
        0,
        "a finished turn with no children holds nothing: {:?}",
        harness.tasks().held_turns()
    );
    let budget = budget_row(&harness, "turn:f0-wrapup");
    assert_eq!(
        budget["parentSpent"],
        json!(2),
        "the wrap-up is charged like any other request: {budget}"
    );
    assert_eq!(
        budget["workRequestLimit"],
        json!(1),
        "the ceiling the caller stated: {budget}"
    );
    assert_eq!(
        budget["poolRequestLimit"],
        json!(2),
        "1 work request + the one wrap-up the loop documents: {budget}"
    );
    assert_eq!(
        budget["available"],
        json!(0),
        "the turn spent its ceiling exactly: {budget}"
    );

    let bodies = endpoint.bodies();
    assert!(
        offered_tools(&bodies[1]).is_empty(),
        "the second request is the wrap-up: it carries no tools"
    );
}

// ---------------------------------------------------------------------------
// ③ an exhausted pool stops the parent, and refuses the next child
// ---------------------------------------------------------------------------

/// A child whose reservation takes the rest of the pool leaves the parent nothing. The
/// parent's next request must not be sent, a second child must be refused rather than
/// promised requests nobody has, and the turn must not report itself finished.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_exhausted_pool_stops_the_next_request_and_refuses_a_new_child() {
    let root = temp_root("exhausted");
    std::fs::write(root.join("workspace").join("notes.txt"), "the note").expect("seed the note");
    let gate = Arc::new(Gate::new());
    let child_gate = Arc::clone(&gate);
    let endpoint = Endpoint::start(Arc::new(move |body: &Value| {
        if offered_tools(body).is_empty() {
            // The parent's one tool-less wrap-up after the pool refused more work.
            return final_text_body("handing back what I have");
        }
        if !offers_tasks(body) {
            // The child: one real piece of work, then a request held at the endpoint so the
            // test can look at the pool while the child is still spending it.
            if tool_results(body).is_empty() {
                return tool_call_body(&wire_name_for(body, "read"), &json!({"path": "notes.txt"}));
            }
            child_gate.wait(15);
            return final_text_body("I read the note.");
        }
        tool_call_body(
            &wire_name_for(body, "spawn"),
            &json!({
                "task": "read notes.txt and say what it holds",
                "workspaceMode": "read_only",
                "detach": true,
                // Asks for far more than the pool holds: the grant is what is left, which is
                // everything the parent has not yet spent.
                "budget": {"modelRequests": 99},
            }),
        )
    }))
    .await;
    let harness = Arc::new(
        Harness::open(config(&root, 3))
            .expect("the harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(endpoint.provider()),
    );
    enable_detached_children(&harness);
    let report = harness
        .run_once(
            identity("turn:f0-exhausted"),
            "submission:f0-exhausted",
            &json!({"text": "delegate the reading"}),
            control(),
        )
        .await
        .expect("the turn ends with a report");

    // The spawn and the one tool-less wrap-up were sent; the work request the pool refused
    // is not a model call, so the count and the wire agree and the user is not billed for
    // an attempt that never left.
    assert_eq!(
        report.model_calls, 2,
        "the spawn and the wrap-up sent, and the refused work never went out ({:?})",
        report.reason_codes
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::BudgetExhausted,
        "a turn whose explicit request pool refused did not finish as a success: {:?}",
        report.reason_codes
    );
    let refusal = report
        .reason_codes
        .first()
        .expect("the budget refusal is recorded");
    assert_eq!(refusal.code, "budget_user_limit");
    // The refusal is decided before dispatch, so the detail names the pool and says nothing
    // that sounds like an endpoint's verdict on the request — the two are different facts
    // and a reader must be able to tell them apart.
    let detail = refusal.detail.as_deref().unwrap_or_default();
    assert!(
        detail.contains("0 left in the pool"),
        "the refusal names the pool it came from: {detail}"
    );
    assert!(
        detail.contains("before anything was sent"),
        "nothing reached the endpoint, and the detail says so: {detail}"
    );
    assert!(
        detail.contains("one wrap-up request without tools"),
        "the wrap-up is named beside the refusal: {detail}"
    );
    assert!(
        detail.contains("pending children 1"),
        "the snapshot names the live child that still holds the pool: {detail}"
    );
    // The child may have charged its first request before this refusal was assembled: the
    // pool reading then shows one spent and one still reserved instead of the untouched
    // two-request reservation. Both interleavings commit the same 1 parent + 2 child units.
    assert!(
        detail.contains("3 of 3 work request(s) committed"),
        "the refusal states the committed total of the pool: {detail}"
    );
    assert!(
        matches!(
            (
                pool_detail_count(detail, "children spent"),
                pool_detail_count(detail, "children reserved")
            ),
            (0, 2) | (1, 1)
        ),
        "the child's spend and reservation are both part of the shared pool reading: {detail}"
    );
    assert!(
        !detail.contains("RequestRejected"),
        "a pool refusal is not an endpoint rejection: {detail}"
    );
    let snapshot_ref = report
        .terminal_event
        .payload
        .get("budgetSnapshotRef")
        .filter(|value| !value.is_null())
        .expect("the explicit-budget refusal names its snapshot");
    let digest = snapshot_ref["digest"].as_str().expect("snapshot digest");
    let snapshot: Value =
        serde_json::from_slice(&harness.store().get_blob(digest).expect("snapshot blob"))
            .expect("snapshot JSON");
    assert_eq!(
        snapshot["budgetMeasurement"]["trigger"]["dimension"],
        json!("model_requests")
    );
    assert_eq!(
        snapshot["budgetMeasurement"]["trigger"]["observed"],
        json!(3)
    );
    assert_eq!(snapshot["budgetMeasurement"]["trigger"]["limit"], json!(3));
    assert_eq!(
        report.answer, "handing back what I have",
        "the wrap-up delivers the words the turn had not given"
    );

    // The child is parked on its second request: the parent's turn is over, the pool is
    // empty, and the running child is why the pool is still held.
    assert!(
        gate.wait_until_parked(10).await,
        "the child never reached the gate"
    );
    let ledger = harness
        .tasks()
        .ledger("turn:f0-exhausted")
        .expect("the running child still needs the pool");
    assert_eq!(ledger.parent_spent, Some(2), "{ledger:?}");
    assert!(
        ledger.parent_wrap_up,
        "the wrap-up took the pool's slot: {ledger:?}"
    );
    assert_eq!(
        ledger.spent_by_child.values().copied().sum::<u64>(),
        2,
        "the child's parked request was charged before it was held: {ledger:?}"
    );
    assert_eq!(
        ledger.available(),
        Some(0),
        "nothing is left for anyone: {ledger:?}"
    );
    assert_eq!(
        harness.tasks().held_turn_count(),
        1,
        "the turn is not finished while its child runs"
    );

    // A new child cannot be promised a request the pool does not have.
    let service = harness.tasks();
    let mut scope = ParentScope::turn(
        "turn:f0-exhausted",
        "session:f0-task1",
        root.join("workspace"),
        3,
    );
    scope.request_bound = pet_harness::tasks::RequestBound::Work(3);
    let refused = service
        .spawn(
            &scope,
            pet_harness::tasks::SpawnRequest {
                task: "another reading".to_string(),
                workspace_mode: pet_harness::tasks::WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: pet_harness::tasks::TaskBudget::requests(1),
                deadline_ms: None,
                role_id: None,
                detach: false,
                origin: Default::default(),
            },
        )
        .await;
    assert!(
        refused.is_err(),
        "an empty pool cannot grant a child a request: {refused:?}"
    );

    gate.release();
    let budget = wait_for_budget_row(&harness, "turn:f0-exhausted").await;

    // Nothing is left holding a pool, and the turn's spend is in the record: the parent's
    // spawn and wrap-up, and the child's two.
    assert_eq!(harness.tasks().held_turn_count(), 0);
    assert!(harness.tasks().ledger("turn:f0-exhausted").is_none());
    assert_eq!(
        endpoint.requests(),
        4,
        "parent spawn + parent wrap-up + the child's two, and no refused request on the wire"
    );
    assert_eq!(budget["parentSpent"], json!(2), "{budget}");
    assert_eq!(budget["parentWrapUp"], json!(true), "{budget}");
    assert_eq!(
        budget["spentByChild"]
            .as_object()
            .and_then(|by_child| by_child.values().next().cloned()),
        Some(json!(2)),
        "{budget}"
    );
    assert_eq!(
        budget["spent"],
        json!(endpoint.requests()),
        "the ledger and the wire count the same requests: {budget}"
    );
    assert_eq!(budget["available"], json!(0), "{budget}");
}

// ---------------------------------------------------------------------------
// ④ the pool outlives the parent's terminal while a child is still spending it
// ---------------------------------------------------------------------------

/// The other half of the reclamation rule: a turn whose child is still running keeps its
/// pool, because that child is still charging it. Dropping it at the parent's terminal would
/// make every charge after the terminal land in a pool nobody reads — the child would spend
/// unbilled.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn the_pool_outlives_the_parent_turn_while_a_child_is_still_running() {
    let root = temp_root("outlives");
    std::fs::write(root.join("workspace").join("notes.txt"), "the note").expect("seed the note");
    let gate = Arc::new(Gate::new());
    let child_gate = Arc::clone(&gate);
    let endpoint = Endpoint::start(Arc::new(move |body: &Value| {
        if !offers_tasks(body) {
            // The child's one request is held at the endpoint until the test lets it answer:
            // the parent's turn ends first, and the pool has to still be there.
            child_gate.wait(45);
            return final_text_body("I read the note.");
        }
        if !tool_results(body).is_empty() {
            return final_text_body("the child is reading it");
        }
        tool_call_body(
            &wire_name_for(body, "spawn"),
            &json!({
                "task": "read notes.txt",
                "workspaceMode": "read_only",
                "detach": true,
                "budget": {"modelRequests": 1},
            }),
        )
    }))
    .await;
    let harness = Arc::new(
        Harness::open(config(&root, 3))
            .expect("the harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(endpoint.provider()),
    );
    enable_detached_children(&harness);
    let report = harness
        .run_once(
            identity("turn:f0-outlives"),
            "submission:f0-outlives",
            &json!({"text": "delegate the reading"}),
            control(),
        )
        .await
        .expect("the turn runs");
    assert_eq!(
        report.model_calls, 2,
        "the spawn round and the answer after the tool result ({:?})",
        report.reason_codes
    );

    // The parent's terminal is written and its child is still parked at the endpoint.
    assert!(
        gate.wait_until_parked(10).await,
        "the child never reached the gate"
    );
    let ledger = harness
        .tasks()
        .ledger("turn:f0-outlives")
        .expect("the child is still spending, so the pool is still there");
    assert_eq!(ledger.parent_spent, Some(2), "{ledger:?}");
    assert_eq!(
        ledger.spent_by_child.values().next().copied(),
        Some(1),
        "the child's request was charged before it was sent: {ledger:?}"
    );
    assert_eq!(
        harness.tasks().held_turn_count(),
        1,
        "the turn is not finished while its child runs"
    );

    gate.release();
    let budget = wait_for_budget_row(&harness, "turn:f0-outlives").await;
    assert_eq!(
        harness.tasks().held_turn_count(),
        0,
        "once the last child settled, nothing is left to bound: held={:?} children={:?}",
        harness.tasks().held_turns(),
        harness.tasks().list("turn:f0-outlives")
    );
    assert!(
        harness.tasks().ledger("turn:f0-outlives").is_none(),
        "the pool is gone with the turn"
    );
    assert_eq!(budget["parentSpent"], json!(2), "{budget}");
    assert_eq!(budget["spent"], json!(3), "{budget}");
    assert_eq!(
        budget["spent"],
        json!(endpoint.requests()),
        "three requests on the wire, three charges: {budget}"
    );
}

// ---------------------------------------------------------------------------
// ⑤ a finished turn holds nothing
// ---------------------------------------------------------------------------

/// The state a turn needs — its pool, its children, its events — is kept only while
/// something can still use it. A turn that ended with no child running has nothing left to
/// bound, so serving many turns must not mean holding one state per turn forever.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_long_run_of_finished_turns_holds_no_state() {
    let root = temp_root("reclaim");
    std::fs::write(root.join("workspace").join("notes.txt"), "the note").expect("seed the note");
    let endpoint = Endpoint::start(Arc::new(|_body: &Value| final_text_body("done"))).await;
    let harness = Arc::new(
        Harness::open(config(&root, 2))
            .expect("the harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(endpoint.provider()),
    );
    for index in 0..3 {
        let turn = format!("turn:f0-reclaim-{index}");
        harness
            .run_once(
                identity(&turn),
                &format!("submission:f0-reclaim-{index}"),
                &json!({"text": "say something"}),
                control(),
            )
            .await
            .expect("the turn runs");
        assert_eq!(
            harness.tasks().held_turn_count(),
            0,
            "turn {index} ended with nothing running, so its state is gone: {:?}",
            harness.tasks().held_turns()
        );
    }
    assert_eq!(endpoint.requests(), 3, "one request per turn, and no more");
    // Every turn's own accounting survived the reclamation.
    for index in 0..3 {
        let budget = budget_row(&harness, &format!("turn:f0-reclaim-{index}"));
        assert_eq!(budget["parentSpent"], json!(1), "{budget}");
    }
}

// ---------------------------------------------------------------------------
// ⑥ the projection must not call the pool ceiling a work limit
// ---------------------------------------------------------------------------

/// `poolRequests` was the *work* ceiling until the pool gained its wrap-up allowance, and a
/// reader that took it for the work cap would now be off by one. The projection states the
/// two numbers under their own names, and keeps the old one meaning what it says.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_projection_states_the_work_limit_and_the_pool_limit_apart() {
    let root = temp_root("projection");
    let harness = Harness::open(config(&root, 3)).expect("the harness opens");
    // The ceiling this turn was given (3, the number the harness was opened with). The
    // projection must report the turn's number, not the process's.
    harness
        .tasks()
        .begin_turn("turn:f0-projection", root.join("workspace"), Some(3))
        .unwrap();
    let tree = harness.tasks().tree("turn:f0-projection");

    assert_eq!(
        tree["workRequestLimit"],
        json!(3),
        "the ceiling the caller stated: {tree}"
    );
    assert_eq!(
        tree["poolRequestLimit"],
        json!(4),
        "what the turn can really spend: the work cap plus the one wrap-up: {tree}"
    );
    assert_eq!(
        tree["poolRequests"],
        json!(4),
        "the old name keeps its own value (the pool), so a reader cannot mistake it for work: \
         {tree}"
    );
    assert_eq!(
        tree["ledger"]["limit"],
        json!(4),
        "the ledger's ceiling is the pool's, the same number as poolRequestLimit: {tree}"
    );
}

// ---------------------------------------------------------------------------
// ⑦ the parent's scope, through the assembly the product builds
// ---------------------------------------------------------------------------

/// A child may only be handed paths inside the scope the parent turn was given. This runs
/// through `Harness::open` — the wiring the product actually assembles — rather than through
/// `ParentScope` built by hand, because the seam that could drop the scope is the wiring.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_child_may_only_be_given_paths_inside_the_parents_scope() {
    let root = temp_root("scope");
    let workspace = root.join("workspace");
    let inside = workspace.join("inside");
    let outside = workspace.join("outside");
    std::fs::create_dir_all(&inside).expect("inside");
    std::fs::create_dir_all(&outside).expect("outside");
    std::fs::write(inside.join("notes.txt"), "the note").expect("seed the note");
    let inside_display = pet_kernel::paths::display_path(&inside);
    let outside_display = pet_kernel::paths::display_path(&outside);
    let inside_for_handler = inside_display.clone();
    let outside_for_handler = outside_display.clone();

    let endpoint = Endpoint::start(Arc::new(move |body: &Value| {
        if !offers_tasks(body) {
            return final_text_body("I read the note.");
        }
        match tool_results(body).len() {
            0 => tool_call_body(
                &wire_name_for(body, "spawn"),
                &json!({
                    "task": "read the note inside the scope",
                    "workspaceMode": "read_only",
                    "allowedPaths": [inside_for_handler],
                    "detach": true,
                    "budget": {"modelRequests": 1},
                }),
            ),
            1 => tool_call_body(
                &wire_name_for(body, "spawn"),
                &json!({
                    "task": "read the note outside the scope",
                    "workspaceMode": "read_only",
                    "allowedPaths": [outside_for_handler],
                    "budget": {"modelRequests": 1},
                }),
            ),
            _ => final_text_body("done"),
        }
    }))
    .await;

    let mut config = config(&root, 4);
    // The scope the policy declares: one root. This is the field the wiring hands to the
    // service, so a child asking for anything else must be refused.
    config.policy.parent_scope_roots = vec![inside_display.clone()];
    let harness = Arc::new(
        Harness::open(config)
            .expect("the harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(endpoint.provider()),
    );
    enable_detached_children(&harness);
    let report = harness
        .run_once(
            identity("turn:f0-scope"),
            "submission:f0-scope",
            &json!({"text": "delegate twice"}),
            control(),
        )
        .await
        .expect("the turn runs");
    assert!(
        report.answer.contains("done"),
        "the turn finished: {:?}",
        report.reason_codes
    );

    // The spawn calls and the child's own request interleave on the wire, so the evidence is
    // looked for rather than indexed: what a model was told is in a tool result somewhere.
    let bodies = endpoint.bodies();
    let results: Vec<String> = bodies.iter().flat_map(tool_results).collect();
    assert!(
        results.iter().any(|result| result.contains("taskId")),
        "a path inside the declared scope is granted: {results:?}"
    );
    assert!(
        results
            .iter()
            .any(|result| result.contains("is outside the scope the parent may hand down")),
        "a path outside the declared scope is refused: {results:?}"
    );

    // The refused spawn created nothing: the turn's accounting names one child.
    let budget = wait_for_budget_row(&harness, "turn:f0-scope").await;
    assert_eq!(
        budget["spentByChild"]
            .as_object()
            .map(|by_child| by_child.len()),
        Some(1),
        "the refused spawn promised nothing: {budget}"
    );
}

/// The same assembly with no declared scope: the paths a spawn asks for are taken as they
/// are, exactly as before this lane touched the wiring.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_empty_parent_scope_leaves_the_childs_paths_unchanged() {
    let root = temp_root("scope-empty");
    let workspace = root.join("workspace");
    let outside = workspace.join("outside");
    std::fs::create_dir_all(&outside).expect("outside");
    let outside_display = pet_kernel::paths::display_path(&outside);
    let outside_for_handler = outside_display.clone();

    let endpoint = Endpoint::start(Arc::new(move |body: &Value| {
        if !offers_tasks(body) {
            return final_text_body("I read what I was pointed at.");
        }
        if tool_results(body).is_empty() {
            return tool_call_body(
                &wire_name_for(body, "spawn"),
                &json!({
                    "task": "look at that directory",
                    "workspaceMode": "read_only",
                    "allowedPaths": [outside_for_handler],
                    "budget": {"modelRequests": 1},
                }),
            );
        }
        final_text_body("done")
    }))
    .await;
    let config = config(&root, 4);
    assert!(
        config.policy.parent_scope_roots.is_empty(),
        "the fixture states no scope"
    );
    let harness = Arc::new(
        Harness::open(config)
            .expect("the harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(endpoint.provider()),
    );
    harness
        .run_once(
            identity("turn:f0-scope-empty"),
            "submission:f0-scope-empty",
            &json!({"text": "delegate"}),
            control(),
        )
        .await
        .expect("the turn runs");

    let results: Vec<String> = endpoint.bodies().iter().flat_map(tool_results).collect();
    assert!(
        results.iter().any(|result| result.contains("taskId")),
        "with no declared scope the request is passed through: {results:?}"
    );
    assert!(
        !results
            .iter()
            .any(|result| result.contains("is outside the scope")),
        "and nothing is refused for being outside a scope that was never stated: {results:?}"
    );
}

// ---------------------------------------------------------------------------
// ⑧ a real child turn produces Progress, and only when its step changes
// ---------------------------------------------------------------------------

/// The child's own steps reach the task history: the tool it started and the model reply that
/// followed it are `Progress` lines, in order, each carrying the child's identity. Nothing
/// else in a plain child turn invents a `Merged` or a `Cancelled`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn lifecycle_events_have_real_producers() {
    let root = temp_root("lifecycle");
    std::fs::write(root.join("workspace").join("notes.txt"), "the note").expect("seed the note");
    let gate = Arc::new(Gate::new());
    let answer_gate = Arc::clone(&gate);
    let endpoint = Endpoint::start(Arc::new(move |body: &Value| {
        if !offers_tasks(body) {
            // The child: read the note, then answer it.
            if tool_results(body).is_empty() {
                return tool_call_body(&wire_name_for(body, "read"), &json!({"path": "notes.txt"}));
            }
            return final_text_body("I read the note.");
        }
        if tool_results(body)
            .iter()
            .any(|result| result.contains("taskId"))
        {
            // The parent's own answer waits here so the test can read the history while the
            // turn that owns it is still alive.
            answer_gate.wait(15);
            return final_text_body("the child is done");
        }
        tool_call_body(
            &wire_name_for(body, "spawn"),
            &json!({
                "task": "read notes.txt and say what it holds",
                "workspaceMode": "read_only",
                "budget": {"modelRequests": 2},
            }),
        )
    }))
    .await;
    let harness = Arc::new(
        Harness::open(config(&root, 4))
            .expect("the harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(endpoint.provider()),
    );
    let turn = "turn:f0-lifecycle";
    let running = tokio::spawn({
        let harness = Arc::clone(&harness);
        async move {
            harness
                .run_once(
                    identity(turn),
                    "submission:f0-lifecycle",
                    &json!({"text": "delegate the reading"}),
                    control(),
                )
                .await
        }
    });

    let events = wait_for_child_result(&harness, turn).await;
    let children = harness.tasks().list(turn);
    assert_eq!(children.len(), 1, "{children:?}");
    let child = &children[0];

    let kinds: Vec<TaskEventKind> = events.iter().map(|event| event.kind).collect();
    assert_eq!(
        kinds.first(),
        Some(&TaskEventKind::Spawned),
        "the history starts with the spawn: {kinds:?}"
    );
    assert_eq!(
        kinds.last(),
        Some(&TaskEventKind::Result),
        "and ends with how the child settled: {kinds:?}"
    );

    let progress: Vec<&pet_harness::tasks::TaskEvent> = events
        .iter()
        .filter(|event| event.kind == TaskEventKind::Progress)
        .collect();
    assert!(
        progress.len() >= 2,
        "a child that reads a file and then answers reports both steps: {:?}",
        notes_of(&events, TaskEventKind::Progress)
    );
    assert!(
        progress
            .iter()
            .any(|event| event.note.as_deref().unwrap_or_default().contains("read")),
        "the tool it started is a step: {:?}",
        notes_of(&events, TaskEventKind::Progress)
    );
    assert!(
        progress
            .iter()
            .any(|event| event.note.as_deref() == Some("model")),
        "the model reply that follows is the next step: {:?}",
        notes_of(&events, TaskEventKind::Progress)
    );
    for event in &progress {
        assert_eq!(event.parent_turn_id, turn, "{event:?}");
        assert_eq!(event.task_id, child.task_id, "{event:?}");
        assert_eq!(event.child_session_id, child.child_session_id, "{event:?}");
    }
    assert!(
        progress
            .windows(2)
            .all(|pair| pair[0].at_ms <= pair[1].at_ms),
        "the history is in the order things happened: {progress:?}"
    );

    assert!(
        !kinds.contains(&TaskEventKind::Merged),
        "a child that was never merged has no merge line: {kinds:?}"
    );
    assert!(
        !kinds.contains(&TaskEventKind::Cancelled),
        "a child that was never stopped has no cancel line: {kinds:?}"
    );

    // The progress lines are a projection of the same spend: folding them back gives the
    // number the pool charged this child, not a second total.
    let live = harness
        .tasks()
        .ledger(turn)
        .expect("the parent turn still holds its pool");
    let folded = fold_tasks(&events, ParentPhase::Running, live.limit);
    let result = events
        .iter()
        .find(|event| event.kind == TaskEventKind::Result)
        .expect("a result line");
    assert_eq!(
        folded.ledger().child_spent(&child.task_id),
        live.child_spent(&child.task_id),
        "the folded history and the live pool agree on what the child spent"
    );
    assert_eq!(
        result.units,
        live.child_spent(&child.task_id),
        "the result states the child's own total"
    );

    gate.release();
    running
        .await
        .expect("the turn task")
        .expect("the turn runs");
    wait_for_budget_row(&harness, turn).await;
    assert_eq!(
        harness.tasks().held_turn_count(),
        0,
        "the turn is reclaimed once nothing is running"
    );
}

/// A step reported twice is one line, not two: the display stream repeats, the history does
/// not. A changed step is a new line.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_repeated_step_is_a_heartbeat_not_a_new_progress_line() {
    let root = temp_root("heartbeat");
    let workspace = root.join("workspace");
    let service = TaskService::new(
        TaskConfig::new(2),
        Arc::new(WaitingRunner),
        root.join("tasks"),
    );
    let scope = ParentScope::turn("turn:f0-heartbeat", "session:parent", &workspace, 8);
    let receipt = service
        .spawn(
            &scope,
            spawn_request("wait for a stop", WorkspaceMode::ReadOnly),
        )
        .await
        .expect("spawned");

    assert!(
        service.record_progress(&receipt.child_session_id, "fs.read notes.txt"),
        "the first report of a step is progress"
    );
    assert!(
        !service.record_progress(&receipt.child_session_id, "fs.read notes.txt"),
        "the same step again is a heartbeat"
    );
    assert!(
        !service.record_progress(&receipt.child_session_id, "fs.read notes.txt"),
        "and a third time is still the same step"
    );
    assert!(
        service.record_progress(&receipt.child_session_id, "model"),
        "a changed step is progress"
    );

    let events = service.events(&scope.parent_turn_id);
    let progress: Vec<&pet_harness::tasks::TaskEvent> = events
        .iter()
        .filter(|event| event.kind == TaskEventKind::Progress)
        .collect();
    assert_eq!(
        progress.len(),
        2,
        "two steps, two lines: {:?}",
        notes_of(&events, TaskEventKind::Progress)
    );
    assert_eq!(progress[0].note.as_deref(), Some("fs.read notes.txt"));
    assert_eq!(progress[1].note.as_deref(), Some("model"));
    assert!(
        progress.iter().all(|event| event.task_id == receipt.task_id
            && event.parent_turn_id == scope.parent_turn_id
            && event.child_session_id == receipt.child_session_id),
        "every line carries the same identity the spawn line did: {progress:?}"
    );
    assert_eq!(
        progress.iter().map(|event| event.units).sum::<u64>(),
        0,
        "this child never spent a request, so its progress lines count none"
    );

    service
        .cancel_child(
            &scope.parent_turn_id,
            "session:parent",
            &receipt.task_id,
            "test cleanup",
        )
        .await
        .expect("the child is stopped");
}

// ---------------------------------------------------------------------------
// ⑨ a merge line exists only when a merge really committed
// ---------------------------------------------------------------------------

/// `Merged` is written by the commit, not by the intention: a wrong digest and a consumed plan
/// write nothing, and the one real commit writes exactly one line for the child it consumed.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_merge_line_is_written_only_by_a_real_commit() {
    let root = temp_root("merge");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("same.txt"), "base").expect("seed the parent file");
    let service = TaskService::new(
        TaskConfig::new(2),
        Arc::new(FileWritingChild),
        root.join("tasks"),
    );
    let scope = ParentScope::turn("turn:f0-merge", "session:parent", &workspace, 12);
    let receipt = service
        .spawn(
            &scope,
            spawn_request("child bytes", WorkspaceMode::IsolatedWrite),
        )
        .await
        .expect("spawned");
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(20);
    while service.read(&receipt.task_id).is_none() && std::time::Instant::now() < deadline {
        tokio::time::sleep(std::time::Duration::from_millis(10)).await;
    }
    assert!(
        service.read(&receipt.task_id).is_some(),
        "the child settled: {:?}",
        service.list(&scope.parent_turn_id)
    );
    assert!(
        notes_of(
            &service.events(&scope.parent_turn_id),
            TaskEventKind::Merged
        )
        .is_empty(),
        "a settled child is not a merged one"
    );

    let identity = child_identity(&scope.parent_turn_id);
    // Nothing was prepared, so nothing can commit — and nothing may be recorded as merged.
    assert_ne!(
        service.commit_merge(&identity, "sha256:nothing").outcome,
        pet_kernel::Outcome::Succeeded,
        "a commit with no frozen plan is refused"
    );
    assert!(
        notes_of(
            &service.events(&scope.parent_turn_id),
            TaskEventKind::Merged
        )
        .is_empty(),
        "a refused commit leaves no merge line"
    );

    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("preparing does not fail")
        .expect("the committed child is a merge input");
    assert_ne!(
        service.commit_merge(&identity, "sha256:wrong").outcome,
        pet_kernel::Outcome::Succeeded,
        "the wrong plan digest is refused"
    );
    assert!(
        notes_of(
            &service.events(&scope.parent_turn_id),
            TaskEventKind::Merged
        )
        .is_empty(),
        "still no merge line"
    );

    let committed = service.commit_merge(&identity, &plan.digest);
    assert_eq!(
        committed.outcome,
        pet_kernel::Outcome::Succeeded,
        "{:?}",
        committed.summary
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("same.txt")).expect("the merged file"),
        "child bytes",
        "the commit really wrote the child's bytes"
    );
    let merged: Vec<pet_harness::tasks::TaskEvent> = service
        .events(&scope.parent_turn_id)
        .into_iter()
        .filter(|event| event.kind == TaskEventKind::Merged)
        .collect();
    assert_eq!(merged.len(), 1, "one commit, one merge line: {merged:?}");
    assert_eq!(merged[0].task_id, receipt.task_id);
    assert_eq!(merged[0].parent_turn_id, scope.parent_turn_id);
    assert_eq!(merged[0].result_revision, 1, "the revision that was merged");
    assert!(
        merged[0]
            .note
            .as_deref()
            .unwrap_or_default()
            .contains("same.txt"),
        "the line says what was applied: {:?}",
        merged[0].note
    );

    // A consumed plan cannot commit twice, so it cannot write a second line either.
    assert_ne!(
        service.commit_merge(&identity, &plan.digest).outcome,
        pet_kernel::Outcome::Succeeded,
        "a consumed plan is refused"
    );
    assert_eq!(
        service
            .events(&scope.parent_turn_id)
            .into_iter()
            .filter(|event| event.kind == TaskEventKind::Merged)
            .count(),
        1,
        "still exactly one merge line"
    );
}

// ---------------------------------------------------------------------------
// ⑩ a cancel settles into exactly one Cancelled line, started vs not_started
// ---------------------------------------------------------------------------

/// A child stopped before it did anything is `not_started`; one stopped in the middle of its
/// work is `started`. Either way the stop is written once.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_child_stopped_before_it_started_is_cancelled_once_as_not_started() {
    let root = temp_root("cancel-not-started");
    let workspace = root.join("workspace");
    let service = TaskService::new(
        TaskConfig::new(2),
        Arc::new(WaitingRunner),
        root.join("tasks"),
    );
    let scope = ParentScope::turn("turn:f0-cancel-idle", "session:parent", &workspace, 8);
    let receipt = service
        .spawn(
            &scope,
            spawn_request("wait for a stop", WorkspaceMode::ReadOnly),
        )
        .await
        .expect("spawned");

    let outcome = service
        .cancel_child(
            &scope.parent_turn_id,
            "session:parent",
            &receipt.task_id,
            "user_stop_child",
        )
        .await
        .expect("the parent may stop its own child");
    assert!(outcome.accepted, "{outcome:?}");
    assert!(outcome.settled, "{outcome:?}");

    let events = service.events(&scope.parent_turn_id);
    let cancelled: Vec<&pet_harness::tasks::TaskEvent> = events
        .iter()
        .filter(|event| event.kind == TaskEventKind::Cancelled)
        .collect();
    assert_eq!(cancelled.len(), 1, "one stop, one line: {cancelled:?}");
    assert_eq!(
        cancelled[0].note.as_deref(),
        Some("not_started"),
        "this child never sent a request: {cancelled:?}"
    );
    assert_eq!(cancelled[0].task_id, receipt.task_id);
    assert_eq!(cancelled[0].parent_turn_id, scope.parent_turn_id);
    assert_eq!(cancelled[0].child_session_id, receipt.child_session_id);

    // The child's own settlement line still says how it ended, and it comes after the stop.
    let results: Vec<&pet_harness::tasks::TaskEvent> = events
        .iter()
        .filter(|event| event.kind == TaskEventKind::Result)
        .collect();
    assert_eq!(results.len(), 1, "{results:?}");
    assert!(
        results[0]
            .note
            .as_deref()
            .unwrap_or_default()
            .starts_with("cancelled"),
        "the result is a cancellation: {:?}",
        results[0].note
    );
    let cancel_at = events
        .iter()
        .position(|event| event.kind == TaskEventKind::Cancelled)
        .expect("a cancel line");
    let result_at = events
        .iter()
        .position(|event| event.kind == TaskEventKind::Result)
        .expect("a result line");
    assert!(
        cancel_at < result_at,
        "the stop is recorded before the settlement it caused: {events:?}"
    );

    // Cancelling again changes nothing: the child is already settled and the line is not
    // written twice.
    let again = service
        .cancel_child(
            &scope.parent_turn_id,
            "session:parent",
            &receipt.task_id,
            "user_stop_child",
        )
        .await
        .expect("a second stop is answered, not raised");
    assert!(!again.accepted, "{again:?}");
    assert_eq!(again.reason, "already_settled", "{again:?}");
    assert_eq!(
        service
            .events(&scope.parent_turn_id)
            .into_iter()
            .filter(|event| event.kind == TaskEventKind::Cancelled)
            .count(),
        1,
        "a second stop writes nothing"
    );
}

/// The same, for a child that really started: its own step is in the history first, so
/// "started" is a fact about the child rather than a guess from the clock.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_child_stopped_while_it_worked_is_cancelled_once_as_started() {
    let root = temp_root("cancel-started");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("notes.txt"), "the note").expect("seed the note");
    let gate = Arc::new(Gate::new());
    let answer_gate = Arc::clone(&gate);
    let endpoint = Endpoint::start(Arc::new(move |body: &Value| {
        if !offers_tasks(body) {
            // The child sleeps in a real tool (cancel-aware), so it is mid-work when stopped.
            return tool_call_body(&wire_name_for(body, "sleep"), &json!({"ms": 30_000}));
        }
        if tool_results(body)
            .iter()
            .any(|result| result.contains("taskId"))
        {
            // Keep the parent turn alive so its history is still readable after the stop.
            answer_gate.wait(15);
            return final_text_body("the child was stopped");
        }
        tool_call_body(
            &wire_name_for(body, "spawn"),
            &json!({
                "task": "hold the turn open until you are stopped",
                "workspaceMode": "read_only",
                "budget": {"modelRequests": 2},
            }),
        )
    }))
    .await;
    let mut config = config(&root, 4);
    // `test.sleep` is the test-only probe: it exists so a turn can be held open and stopped.
    config.test_tools = true;
    let harness = Arc::new(
        Harness::open(config)
            .expect("the harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(endpoint.provider()),
    );
    let turn = "turn:f0-cancel-started";
    let running = tokio::spawn({
        let harness = Arc::clone(&harness);
        async move {
            harness
                .run_once(
                    identity(turn),
                    "submission:f0-cancel-started",
                    &json!({"text": "delegate the waiting"}),
                    control(),
                )
                .await
        }
    });

    // Wait until the child has really started: its own step is in the history.
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(30);
    let mut started = false;
    while std::time::Instant::now() < deadline && !started {
        started = harness.tasks().events(turn).iter().any(|event| {
            event.kind == TaskEventKind::Progress
                && event.note.as_deref().unwrap_or_default().contains("sleep")
        });
        if !started {
            tokio::time::sleep(std::time::Duration::from_millis(20)).await;
        }
    }
    assert!(
        started,
        "the child never reported the step it is stopped in: {:?}",
        harness.tasks().events(turn)
    );
    let child = harness.tasks().list(turn);
    assert_eq!(child.len(), 1, "{child:?}");
    let task_id = child[0].task_id.clone();

    let outcome = harness
        .tasks()
        .cancel_child(turn, "session:f0-task1", &task_id, "user_stop_child")
        .await
        .expect("the parent may stop its own child");
    assert!(outcome.accepted, "{outcome:?}");
    assert!(outcome.settled, "{outcome:?}");

    let events = harness.tasks().events(turn);
    let cancelled: Vec<&pet_harness::tasks::TaskEvent> = events
        .iter()
        .filter(|event| event.kind == TaskEventKind::Cancelled)
        .collect();
    assert_eq!(cancelled.len(), 1, "one stop, one line: {cancelled:?}");
    assert_eq!(
        cancelled[0].note.as_deref(),
        Some("started"),
        "this child had already spent a request: {cancelled:?}"
    );
    let results: Vec<&pet_harness::tasks::TaskEvent> = events
        .iter()
        .filter(|event| event.kind == TaskEventKind::Result)
        .collect();
    assert_eq!(results.len(), 1, "{results:?}");
    assert!(
        results[0]
            .note
            .as_deref()
            .unwrap_or_default()
            .starts_with("cancelled"),
        "{:?}",
        results[0].note
    );

    let again = harness
        .tasks()
        .cancel_child(turn, "session:f0-task1", &task_id, "user_stop_child")
        .await
        .expect("a second stop is answered");
    assert!(!again.accepted, "{again:?}");
    assert_eq!(
        harness
            .tasks()
            .events(turn)
            .into_iter()
            .filter(|event| event.kind == TaskEventKind::Cancelled)
            .count(),
        1,
        "a second stop writes nothing"
    );

    gate.release();
    running
        .await
        .expect("the turn task")
        .expect("the turn runs");
    wait_for_budget_row(&harness, turn).await;
    assert_eq!(harness.tasks().held_turn_count(), 0);
}

// ---------------------------------------------------------------------------
// ⑪ a commit that dies on its second file leaves the parent tree as it was
// ---------------------------------------------------------------------------

/// Writes two files the parent already had and one it did not: a merge with more than one file,
/// which is the only shape in which "half of it happened" is possible at all, and both kinds of
/// undo — put bytes back, and remove something that was never there.
struct MultiFileChild;

impl ChildRunner for MultiFileChild {
    fn run(&self, ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async move {
            let mut changed = Vec::new();
            for name in ["a.txt", "aa.txt", "b.txt"] {
                let bytes = format!("child {name}");
                let path = ctx.workspace_root.join(name);
                if let Err(error) = std::fs::write(&path, bytes.as_bytes()) {
                    return ChildRunOutcome::failed(format!("the child could not write: {error}"));
                }
                let after = pet_kernel::canonical::sha256_digest(bytes.as_bytes());
                changed.push(match ctx.base.get(name) {
                    Some(before) => ChangedPath::modified(name, before.clone(), after),
                    None => ChangedPath::added(name, after),
                });
            }
            ChildRunOutcome {
                kind: ResultKind::Committed,
                summary: "two files rewritten, one added".to_string(),
                changed_paths: changed,
                artifact_refs: Vec::new(),
                verification_state: VerificationState::Unverified,
            }
        })
    }
}

/// A merge that applies its first file and then fails on its second must not leave the parent
/// tree half-merged.
///
/// This is the shape the review found: the commit wrote file by file, so a failure on file two
/// left file one rewritten in the user's tree while the tool reported an ordinary failure and
/// the history carried no `Merged` line — the workspace and the record disagreed, and there was
/// no line saying they did.
///
/// The failure is injected at the second file's write, deterministically: the destination is
/// read-only, so the atomic publish refuses it while reading it is still fine. The first file is
/// written before that point, which is exactly the state that has to be undone.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_commit_that_fails_on_its_second_file_leaves_the_parent_tree_untouched() {
    let root = temp_root("merge-rollback");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("a.txt"), "base a").expect("seed a");
    std::fs::write(workspace.join("b.txt"), "base b").expect("seed b");
    let service = TaskService::new(
        TaskConfig::new(2),
        Arc::new(MultiFileChild),
        root.join("tasks"),
    );
    let scope = ParentScope::turn("turn:f0-rollback", "session:parent", &workspace, 12);
    let receipt = service
        .spawn(
            &scope,
            spawn_request("two files and an addition", WorkspaceMode::IsolatedWrite),
        )
        .await
        .expect("spawned");
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(20);
    while service.read(&receipt.task_id).is_none() && std::time::Instant::now() < deadline {
        tokio::time::sleep(std::time::Duration::from_millis(10)).await;
    }
    assert!(
        service.read(&receipt.task_id).is_some(),
        "the child settled"
    );

    let identity = child_identity(&scope.parent_turn_id);
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("preparing does not fail")
        .expect("the committed child is a merge input");
    assert_eq!(
        plan.paths.len(),
        3,
        "this merge really touches three files: {:?}",
        plan.paths
    );

    // The second file's publish will be refused; reading it still works.
    let blocked = workspace.join("b.txt");
    let original = std::fs::metadata(&blocked)
        .expect("b.txt exists")
        .permissions();
    let mut read_only = original.clone();
    read_only.set_readonly(true);
    std::fs::set_permissions(&blocked, read_only).expect("b.txt is read-only");

    let refused = service.commit_merge(&identity, &plan.digest);
    assert_ne!(
        refused.outcome,
        pet_kernel::Outcome::Succeeded,
        "the commit cannot succeed when its second file cannot be written: {:?}",
        refused.summary
    );

    // The point of the whole test: the files the commit did apply are not left changed.
    assert_eq!(
        std::fs::read_to_string(workspace.join("a.txt")).expect("a.txt is still there"),
        "base a",
        "the file the commit did apply was put back to its pre-merge bytes"
    );
    assert!(
        !workspace.join("aa.txt").exists(),
        "the file the commit added was removed again"
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("b.txt")).expect("b.txt is still there"),
        "base b",
        "the file the commit could not write was never changed"
    );

    // Nothing was consumed and no merge line was written: the record and the tree agree.
    assert!(
        notes_of(
            &service.events(&scope.parent_turn_id),
            TaskEventKind::Merged
        )
        .is_empty(),
        "a failed commit writes no merge line"
    );
    let retryable = service
        .prepare_merge(&identity)
        .await
        .expect("preparing still does not fail")
        .expect("the result is still unconsumed, so the merge can be retried");
    assert_eq!(
        retryable.digest, plan.digest,
        "the retry is the same plan, not a new one"
    );

    // Clear the obstacle: the same commit now really applies both files, once.
    std::fs::set_permissions(&blocked, original).expect("b.txt is writable again");
    let committed = service.commit_merge(&identity, &plan.digest);
    assert_eq!(
        committed.outcome,
        pet_kernel::Outcome::Succeeded,
        "{:?}",
        committed.summary
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("a.txt")).expect("a.txt"),
        "child a.txt"
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("aa.txt")).expect("aa.txt"),
        "child aa.txt"
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("b.txt")).expect("b.txt"),
        "child b.txt"
    );
    assert_eq!(
        service
            .events(&scope.parent_turn_id)
            .into_iter()
            .filter(|event| event.kind == TaskEventKind::Merged)
            .count(),
        1,
        "the retry that worked wrote the one merge line"
    );
}

// ---------------------------------------------------------------------------
// ⑫ a rollback that cannot finish is reported as an unknown state, with evidence
// ---------------------------------------------------------------------------

/// A child that deletes one file and rewrites the other: the merge then has a delete to apply
/// (which no temporary file can block) and a write to fail on.
struct DeletingChild;

impl ChildRunner for DeletingChild {
    fn run(&self, ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async move {
            let deleted = ctx.workspace_root.join("a.txt");
            if let Err(error) = std::fs::remove_file(&deleted) {
                return ChildRunOutcome::failed(format!("the child could not delete: {error}"));
            }
            let bytes = "child b.txt";
            let path = ctx.workspace_root.join("b.txt");
            if let Err(error) = std::fs::write(&path, bytes.as_bytes()) {
                return ChildRunOutcome::failed(format!("the child could not write: {error}"));
            }
            ChildRunOutcome {
                kind: ResultKind::Committed,
                summary: "one deleted, one written".to_string(),
                changed_paths: vec![
                    ChangedPath::deleted("a.txt", ctx.base["a.txt"].clone()),
                    ChangedPath::modified(
                        "b.txt",
                        ctx.base.get("b.txt").cloned().unwrap_or_default(),
                        pet_kernel::canonical::sha256_digest(bytes.as_bytes()),
                    ),
                ],
                artifact_refs: Vec::new(),
                verification_state: VerificationState::Unverified,
            }
        })
    }
}

/// When the undo itself cannot finish, the tool must not answer with an ordinary failure and
/// must not answer with success: the tree is in a state nobody proved, and the record has to
/// say which file disagrees.
///
/// The sabotage is deterministic. The delete of `a.txt` is applied (removing a file needs no
/// temporary), then `b.txt`'s publish is refused because the destination is read-only; undoing
/// the delete publishes `a.txt` again, and the test removes that restored file at the
/// `after_restore_before_readback` failpoint so the undo's verification cannot prove it is
/// back. Nothing about this is a timing race: the seam is explicit.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_rollback_that_cannot_finish_is_reported_as_unknown_with_evidence() {
    let root = temp_root("merge-rollback-unknown");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("a.txt"), "base a").expect("seed a");
    std::fs::write(workspace.join("b.txt"), "base b").expect("seed b");
    let service = TaskService::new(
        TaskConfig::new(2),
        Arc::new(DeletingChild),
        root.join("tasks"),
    );
    let scope = ParentScope::turn("turn:f0-unknown", "session:parent", &workspace, 12);
    let receipt = service
        .spawn(
            &scope,
            spawn_request("delete and write", WorkspaceMode::IsolatedWrite),
        )
        .await
        .expect("spawned");
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(20);
    while service.read(&receipt.task_id).is_none() && std::time::Instant::now() < deadline {
        tokio::time::sleep(std::time::Duration::from_millis(10)).await;
    }
    assert!(
        service.read(&receipt.task_id).is_some(),
        "the child settled"
    );

    let identity = child_identity(&scope.parent_turn_id);
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("preparing does not fail")
        .expect("the committed child is a merge input");

    // The two obstacles: `b.txt` cannot be published, and the restored `a.txt` is removed
    // after its restore but before the rollback's read-back verification.
    let blocked = workspace.join("b.txt");
    let mut permissions = std::fs::metadata(&blocked).expect("b.txt").permissions();
    permissions.set_readonly(true);
    std::fs::set_permissions(&blocked, permissions).expect("b.txt is read-only");
    let seam = pet_kernel::failpoint::arm(&format!(
        "tasks.merge.rollback.after_restore_before_readback.{}",
        pet_kernel::paths::display_path(&workspace.join("a.txt"))
    ));
    let commit_service = Arc::clone(&service);
    let commit_identity = identity.clone();
    let commit_digest = plan.digest.clone();
    let commit = tokio::task::spawn_blocking(move || {
        commit_service.commit_merge(&commit_identity, &commit_digest)
    });
    let hit = seam.wait_hit(std::time::Duration::from_secs(10));
    if !hit {
        seam.release();
    }
    assert!(
        hit,
        "the rollback restored a.txt and paused before its read-back"
    );
    std::fs::remove_file(workspace.join("a.txt")).expect("remove the restored file");
    seam.release();
    let execution = tokio::time::timeout(std::time::Duration::from_secs(10), commit)
        .await
        .expect("commit finishes")
        .expect("commit joins");
    assert_eq!(
        execution.outcome,
        pet_kernel::Outcome::OutcomeUnknown,
        "a tree nobody proved is not a plain failure and not a success: {}",
        execution.summary
    );
    assert!(
        execution.side_effect_started,
        "the delete did happen, so an effect started"
    );
    assert!(
        execution.summary.contains("could NOT be fully rolled back"),
        "the summary states what is unknown: {}",
        execution.summary
    );
    let details = execution
        .details
        .clone()
        .expect("the evidence travels with it");
    let rollback = &details["rollback"];
    assert_eq!(
        rollback["failedCount"],
        json!(1),
        "the file that could not be put back is counted: {details}"
    );
    let failed = rollback["failed"]
        .as_array()
        .expect("the failed list")
        .first()
        .cloned()
        .expect("one failed path");
    assert_eq!(failed["path"], json!("a.txt"), "{failed}");
    assert!(
        !failed["error"].as_str().unwrap_or_default().is_empty(),
        "the reason the undo failed is recorded: {failed}"
    );
    assert_eq!(
        failed["observed"],
        json!(null),
        "and what is actually on disk now: {failed}"
    );
    // The real state, stated as it is: the file the merge deleted is still gone.
    assert!(
        !workspace.join("a.txt").exists(),
        "the record and the tree agree that a.txt is missing"
    );
    assert!(
        notes_of(
            &service.events(&scope.parent_turn_id),
            TaskEventKind::Merged
        )
        .is_empty(),
        "an unknown outcome is not a merge line"
    );

    // Leave the store's obligations tidy: the plan was never consumed, so a retry is possible
    // once the world is repaired (that path is the other test's job).
}

// ---------------------------------------------------------------------------
// ⑬ a failed commit must also give back the results it had already claimed
// ---------------------------------------------------------------------------

/// Writes one file, named by its instruction: two children, two files, two merge inputs.
struct FilePerInstruction;

impl ChildRunner for FilePerInstruction {
    fn run(&self, ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async move {
            let name = ctx.instruction.trim().to_string();
            let bytes = format!("child {name}");
            let path = ctx.workspace_root.join(&name);
            if let Err(error) = std::fs::write(&path, bytes.as_bytes()) {
                return ChildRunOutcome::failed(format!("the child could not write: {error}"));
            }
            ChildRunOutcome {
                kind: ResultKind::Committed,
                summary: format!("wrote {name}"),
                changed_paths: vec![match ctx.base.get(&name) {
                    Some(before) => ChangedPath::modified(
                        &name,
                        before.clone(),
                        pet_kernel::canonical::sha256_digest(bytes.as_bytes()),
                    ),
                    None => ChangedPath::added(
                        &name,
                        pet_kernel::canonical::sha256_digest(bytes.as_bytes()),
                    ),
                }],
                artifact_refs: Vec::new(),
                verification_state: VerificationState::Unverified,
            }
        })
    }
}

/// A commit that claims the children's results one by one must give every claim back when a
/// later one cannot be taken — otherwise the parent's next attempt is refused as "already
/// consumed", the tree is untouched, and the work is stranded in a state nobody can act on.
///
/// The refusal is injected where the product can really meet one: the second result is already
/// consumed in the store (another writer took it, or a previous attempt half-finished). Today
/// that answer is **ignored** — `task_mark_consumed` returns `false` and the commit carries on —
/// so this test's first job is to prove the commit does not silently succeed while a result it
/// claims was never claimed by it.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_failed_commit_gives_back_the_results_it_had_already_claimed() {
    let root = temp_root("merge-claims");
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("a.txt"), "base a").expect("seed a");
    std::fs::write(workspace.join("b.txt"), "base b").expect("seed b");
    let store = pet_store::Store::open(pet_store::StoreOptions::new(
        root.join("store"),
        "profile:f0-task1",
        "instance:f0-task1",
        1,
    ))
    .expect("store");
    let service = TaskService::new(
        TaskConfig::new(2),
        Arc::new(FilePerInstruction),
        root.join("tasks"),
    )
    .with_store(store.clone());
    let scope = ParentScope::turn("turn:f0-claims", "session:parent", &workspace, 12);
    for name in ["a.txt", "b.txt"] {
        service
            .spawn(&scope, spawn_request(name, WorkspaceMode::IsolatedWrite))
            .await
            .expect("spawned");
    }
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(20);
    while service
        .list(&scope.parent_turn_id)
        .iter()
        .any(|child| !child.phase.is_terminal())
        && std::time::Instant::now() < deadline
    {
        tokio::time::sleep(std::time::Duration::from_millis(10)).await;
    }
    assert!(
        service
            .list(&scope.parent_turn_id)
            .iter()
            .all(|child| child.phase.is_terminal()),
        "both children settled: {:?}",
        service.list(&scope.parent_turn_id)
    );

    let identity = child_identity(&scope.parent_turn_id);
    let plan = service
        .prepare_merge(&identity)
        .await
        .expect("preparing does not fail")
        .expect("both committed children are merge inputs");
    assert_eq!(
        plan.paths.len(),
        2,
        "two children, two files: {:?}",
        plan.paths
    );
    // The plan's inputs are the children in task-id order, so the largest id is the claim the
    // commit takes last — which is the one this test makes impossible.
    let mut settled: Vec<(String, u64)> = service
        .list(&scope.parent_turn_id)
        .iter()
        .filter_map(|child| {
            child
                .result
                .as_ref()
                .map(|result| (child.task_id.clone(), result.result_revision))
        })
        .collect();
    settled.sort();
    assert_eq!(settled.len(), 2, "two results to claim: {settled:?}");
    let first_task = settled[0].0.clone();
    let (second_task, second_revision) = settled[1].clone();

    // The injection: the last result is already **merged** in the store. Nothing else about the
    // plan is wrong, so a commit that stops here has to give the earlier claim back.
    //
    // It is the *success credential* that makes a claim untakeable (F3B C3): a bare claim with no
    // credential is the residue of a failed commit and is adopted by the retry, which is a
    // different case from this one — here the result really is in the parent's tree already.
    let entry = pet_store::tasks::MergeEntry::new(second_task.clone(), second_revision);
    store
        .claim_merge_results(std::slice::from_ref(&entry), "2026-11-22T00:00:00.000Z")
        .expect("the store takes the claim");
    store
        .commit_merge_results(std::slice::from_ref(&entry), "2026-11-22T00:00:00.000Z")
        .expect("the last result is now recorded as merged");

    let refused = service.commit_merge(&identity, &plan.digest);
    assert_ne!(
        refused.outcome,
        pet_kernel::Outcome::Succeeded,
        "a claim this commit cannot take is not a merge: {}",
        refused.summary
    );

    // Every file is back, because the files were written before the claims were taken.
    for (name, base) in [("a.txt", "base a"), ("b.txt", "base b")] {
        assert_eq!(
            std::fs::read_to_string(workspace.join(name)).expect("the file is there"),
            base,
            "{name} was put back"
        );
    }

    // The first claim was taken and must be given back — in the store and in memory. The store
    // is the one that outlives this process, so it is the one that has to say "not consumed".
    let rows = store
        .task_results(&scope.parent_turn_id)
        .expect("the results are readable");
    let consumed: Vec<String> = rows
        .iter()
        .filter(|row| row.consumed_at.is_some())
        .map(|row| row.task_id.clone())
        .collect();
    assert_eq!(
        consumed,
        vec![second_task.clone()],
        "only the claim this test injected is consumed; the commit's own claim was given back: {rows:?}"
    );
    assert!(
        !consumed.contains(&first_task),
        "the earlier claim was released: {rows:?}"
    );

    // ... and in memory: the frozen plan is still whole, so the same digest can be committed.
    let retryable = service
        .prepare_merge(&identity)
        .await
        .expect("preparing still does not fail")
        .expect("both results are still available to merge");
    assert_eq!(
        retryable.digest, plan.digest,
        "the retry is the same plan over the same inputs, not a smaller one"
    );
    assert_eq!(
        retryable.paths.len(),
        2,
        "the retry still covers both files, so both children are still in it: {:?}",
        retryable.paths
    );

    // Repair the world this test broke, then the same frozen plan commits for real. The
    // injection set **both** facts (claim + success credential), so undoing it clears both; a
    // release on its own would leave a result the store still says is merged.
    {
        let database = root.join("store").join("harness.sqlite3");
        let connection = rusqlite::Connection::open(&database).expect("open store");
        let changed = connection
            .execute(
                "UPDATE task_results SET consumed_at = NULL, merge_claim_at = NULL,                  merge_committed_at = NULL WHERE task_id = ?1 AND result_revision = ?2",
                rusqlite::params![second_task, second_revision as i64],
            )
            .expect("the injection is undone");
        assert_eq!(changed, 1, "one injected row");
    }
    let committed = service.commit_merge(&identity, &retryable.digest);
    assert_eq!(
        committed.outcome,
        pet_kernel::Outcome::Succeeded,
        "{:?}",
        committed.summary
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("a.txt")).expect("a.txt"),
        "child a.txt"
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("b.txt")).expect("b.txt"),
        "child b.txt"
    );
    let merged = service
        .events(&scope.parent_turn_id)
        .into_iter()
        .filter(|event| event.kind == TaskEventKind::Merged)
        .collect::<Vec<_>>();
    assert_eq!(
        merged.len(),
        2,
        "one merge line per input, and no duplicate from the failed attempt: {merged:?}"
    );
    let mut merged_tasks: Vec<String> = merged.iter().map(|event| event.task_id.clone()).collect();
    merged_tasks.sort();
    let mut expected = vec![first_task.clone(), second_task.clone()];
    expected.sort();
    assert_eq!(merged_tasks, expected, "both inputs, once each");
    let after = store
        .task_results(&scope.parent_turn_id)
        .expect("the results are readable");
    assert!(
        after.iter().all(|row| row.consumed_at.is_some()),
        "the successful commit consumed both results: {after:?}"
    );
}

// ---------------------------------------------------------------------------
// ⑭ `taskChildren` is a real configuration
// ---------------------------------------------------------------------------

/// The execution document `harness.execution`, with `taskChildren` only when the test states it.
fn execution_document(task_children: Option<Value>) -> Value {
    let mut document = json!({
        "workspace": {"workspaceId": "ws:f0", "canonicalPath": "D:/fake/workspace"},
        "execTier": "workspace",
        "approvalMode": "ask",
        "budgets": {
            "maxRequests": 40, "maxInputTokens": 400000,
            "maxOutputTokens": 32000, "maxWallClockSeconds": 1800
        },
        "disabledTools": [],
        "hostServices": {"webSearchEngine": "none"}
    });
    if let Some(value) = task_children {
        document["taskChildren"] = value;
    }
    document
}

fn seed_execution(
    service: &pet_harness::config_service::ConfigService,
    task_children: Option<Value>,
) -> Result<(), pet_harness::config_service::ConfigError> {
    use pet_harness::config_service::{ConfigService, LiveState, PatchRequest};
    // Each save is its own mutation (a reused id is idempotency, not a second save) and names
    // the revision it read, so a save in a test is the same CAS a panel does.
    static SEED: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(1);
    let expected = service
        .get(ConfigService::EXECUTION)?
        .map(|row| row.revision);
    let mutation = SEED.fetch_add(1, std::sync::atomic::Ordering::SeqCst);
    service.patch(
        PatchRequest {
            namespace: ConfigService::EXECUTION.to_string(),
            expected_revision: expected,
            patch: execution_document(task_children),
            mutation_id: format!("mutation:f0-task4-seed-{mutation}"),
        },
        &LiveState::idle(),
    )?;
    Ok(())
}

/// A service on this store with `launch_default` as what the process was started with, and a
/// runner whose children wait until they are cancelled (so "running" is a state a test can hold).
fn task_service_with_store(
    root: &Path,
    store: &pet_store::Store,
    launch_default: usize,
) -> Arc<TaskService> {
    TaskService::new(
        TaskConfig::new(launch_default),
        Arc::new(WaitingRunner),
        root.join("tasks"),
    )
    .with_store(store.clone())
}

fn store_at(root: &Path) -> pet_store::Store {
    pet_store::Store::open(pet_store::StoreOptions::new(
        root.join("store"),
        "profile:f0-task1",
        "instance:f0-task1",
        1,
    ))
    .expect("store")
}

/// `taskChildren: 0` refuses every new child; a child already running is not stopped by it.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn task_children_zero_refuses_new_spawns_and_leaves_running_children_alone() {
    use pet_harness::config_service::ConfigService;
    let root = temp_root("children-zero");
    let store = store_at(&root);
    let config = ConfigService::new(store.clone());
    let service = task_service_with_store(&root, &store, 2);
    let scope = ParentScope::turn(
        "turn:f0-children",
        "session:parent",
        root.join("workspace"),
        32,
    );

    // The launch default allows two; the document says none.
    seed_execution(&config, Some(json!(0))).expect("a whole number in range is accepted");
    let refused = service
        .spawn(
            &scope,
            spawn_request("do not start me", WorkspaceMode::ReadOnly),
        )
        .await;
    assert!(
        matches!(refused, Err(pet_harness::tasks::TaskError::SubtasksOff)),
        "taskChildren 0 refuses a new child: {refused:?}"
    );

    // The cap is a spawn-time gate, not a stop: a child that is already running keeps running.
    seed_execution(&config, Some(json!(2))).expect("two is accepted");
    let running = service
        .spawn(&scope, spawn_request("wait", WorkspaceMode::ReadOnly))
        .await
        .expect("a child may start once the cap allows it");
    seed_execution(&config, Some(json!(0))).expect("back to zero");
    let children = service.list(&scope.parent_turn_id);
    assert_eq!(children.len(), 1, "the running child is still there");
    assert!(
        !children[0].phase.is_terminal(),
        "and it is still running: a save does not kill it"
    );
    service
        .cancel_child(
            &scope.parent_turn_id,
            "session:parent",
            &running.task_id,
            "test cleanup",
        )
        .await
        .expect("the parent may stop its own child");
}

/// `1`, `2` and `4` are the real cap on children that are not terminal.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn task_children_caps_the_running_children_at_the_number_it_states() {
    use pet_harness::config_service::ConfigService;
    for cap in [1usize, 2, 4] {
        let root = temp_root(&format!("children-cap-{cap}"));
        let store = store_at(&root);
        let config = ConfigService::new(store.clone());
        // The launch default is deliberately not the cap: the document is what decides.
        let service = task_service_with_store(&root, &store, 4);
        let scope = ParentScope::turn("turn:f0-cap", "session:parent", root.join("workspace"), 32);
        seed_execution(&config, Some(json!(cap))).expect("a cap in range is accepted");

        let mut started = Vec::new();
        for index in 0..cap {
            let receipt = service
                .spawn(
                    &scope,
                    spawn_request(&format!("child {index}"), WorkspaceMode::ReadOnly),
                )
                .await
                .unwrap_or_else(|error| panic!("cap {cap}: child {index} must start: {error}"));
            started.push(receipt.task_id);
        }
        // F3 Task 2: the cap is a gate in front of **starting** work. The spawn past it is
        // accepted and **queued** — it must not run, and the running count must stay at the cap.
        let queued = service
            .spawn(
                &scope,
                spawn_request("one too many", WorkspaceMode::ReadOnly),
            )
            .await
            .unwrap_or_else(|error| {
                panic!("cap {cap}: the extra spawn is queued, not refused: {error}")
            });
        assert_eq!(queued.status, "queued", "cap {cap}");
        assert_eq!(
            queued.granted_requests, 0,
            "a queued child reserves nothing"
        );
        assert_eq!(
            service.child(&queued.task_id).map(|child| child.phase),
            Some(pet_harness::tasks::ChildPhase::Queued),
            "cap {cap}: it has not started"
        );
        let running = service
            .list(&scope.parent_turn_id)
            .into_iter()
            .filter(|child| child.phase == pet_harness::tasks::ChildPhase::Running)
            .count();
        assert_eq!(
            running, cap,
            "cap {cap}: the running count never exceeds the cap"
        );
        let tree = service.tree(&scope.parent_turn_id);
        assert_eq!(tree["maxChildren"], json!(cap));
        assert_eq!(
            tree["pendingChildren"],
            json!(cap + 1),
            "cap {cap}: every non-terminal child counts, including the queued one: {tree}"
        );
        assert_eq!(
            tree["queuedChildren"],
            json!(1),
            "cap {cap}: the extra spawn is the one child waiting for a slot: {tree}"
        );
        for task_id in started {
            service
                .cancel_child(
                    &scope.parent_turn_id,
                    "session:parent",
                    &task_id,
                    "test cleanup",
                )
                .await
                .expect("cleanup");
        }
    }
}

/// No `taskChildren` in the document: the launch default still decides, unchanged.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_document_without_task_children_keeps_the_launch_default() {
    use pet_harness::config_service::ConfigService;
    let root = temp_root("children-default");
    let store = store_at(&root);
    let config = ConfigService::new(store.clone());
    let service = task_service_with_store(&root, &store, 1);
    let scope = ParentScope::turn(
        "turn:f0-default",
        "session:parent",
        root.join("workspace"),
        32,
    );
    seed_execution(&config, None).expect("a document without the key is valid");

    let first = service
        .spawn(&scope, spawn_request("first", WorkspaceMode::ReadOnly))
        .await
        .expect("the launch default allows one");
    let second = service
        .spawn(&scope, spawn_request("second", WorkspaceMode::ReadOnly))
        .await
        .expect("the launch default still gates **starting**, and the extra one is queued");
    assert_eq!(
        second.status, "queued",
        "the launch default is still one: {second:?}"
    );
    assert_eq!(service.tree(&scope.parent_turn_id)["maxChildren"], json!(1));
    service
        .cancel_child(
            &scope.parent_turn_id,
            "session:parent",
            &first.task_id,
            "test cleanup",
        )
        .await
        .expect("cleanup");
}

/// `-1`, `5`, `"2"` and `true` are refused, and nothing is written.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_bad_task_children_is_refused_and_the_document_is_not_written() {
    use pet_harness::config_service::{ConfigError, ConfigService};
    let root = temp_root("children-bad");
    let store = store_at(&root);
    let config = ConfigService::new(store.clone());

    for bad in [json!(-1), json!(5), json!("2"), json!(true)] {
        let outcome = seed_execution(&config, Some(bad.clone()));
        match outcome {
            Err(ConfigError::Invalid(errors)) => {
                assert!(
                    errors.iter().any(|error| error.path == "taskChildren"),
                    "{bad}: the refusal must name the field: {errors:?}"
                );
            }
            other => panic!("{bad} must be refused, got {other:?}"),
        }
        assert!(
            store
                .config_get(ConfigService::EXECUTION)
                .expect("readable")
                .is_none(),
            "{bad}: nothing may be written for a refused save"
        );
    }

    // ... and the values that are allowed land as a number a reader can take.
    seed_execution(&config, Some(json!(3))).expect("3 is in range");
    let row = store
        .config_get(ConfigService::EXECUTION)
        .expect("readable")
        .expect("the namespace exists");
    assert_eq!(row.document["taskChildren"], json!(3));
}

/// A save in the middle of a turn changes the next spawn only; a restart reads the value again.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_cap_saved_at_runtime_applies_to_the_next_spawn_and_survives_a_restart() {
    use pet_harness::config_service::ConfigService;
    let root = temp_root("children-runtime");
    let store = store_at(&root);
    let config = ConfigService::new(store.clone());
    let service = task_service_with_store(&root, &store, 4);
    let scope = ParentScope::turn(
        "turn:f0-runtime",
        "session:parent",
        root.join("workspace"),
        32,
    );
    seed_execution(&config, Some(json!(4))).expect("four is accepted");
    let first = service
        .spawn(&scope, spawn_request("first", WorkspaceMode::ReadOnly))
        .await
        .expect("spawned");
    let second = service
        .spawn(&scope, spawn_request("second", WorkspaceMode::ReadOnly))
        .await
        .expect("spawned");

    // Lower the cap while two children are running.
    seed_execution(&config, Some(json!(1))).expect("one is accepted");
    assert_eq!(
        service.list(&scope.parent_turn_id).len(),
        2,
        "the two running children are not killed by the save"
    );
    let queued = service
        .spawn(&scope, spawn_request("third", WorkspaceMode::ReadOnly))
        .await
        .expect("a spawn past the new cap is queued, not refused");
    assert_eq!(
        queued.status, "queued",
        "the new cap governs the next spawn"
    );
    assert_eq!(
        service.child(&queued.task_id).map(|child| child.phase),
        Some(pet_harness::tasks::ChildPhase::Queued)
    );

    // The cap counts children that are **running**: once both have settled, one may start.
    for task_id in [&first.task_id, &second.task_id] {
        service
            .cancel_child(&scope.parent_turn_id, "session:parent", task_id, "done")
            .await
            .expect("cleanup");
    }
    service
        .spawn(&scope, spawn_request("third", WorkspaceMode::ReadOnly))
        .await
        .expect("with nothing running, the cap of one has room");

    // A restart (a new service over the same store) reads the stored value, not the launch one.
    let restarted = task_service_with_store(&root, &store, 4);
    let other = ParentScope::turn(
        "turn:f0-runtime-2",
        "session:parent",
        root.join("workspace"),
        32,
    );
    assert_eq!(
        restarted.tree(&other.parent_turn_id)["maxChildren"],
        json!(1),
        "the stored cap is what a restarted process enforces"
    );
    for child in service.list(&scope.parent_turn_id) {
        if !child.phase.is_terminal() {
            service
                .cancel_child(
                    &scope.parent_turn_id,
                    "session:parent",
                    &child.task_id,
                    "cleanup",
                )
                .await
                .expect("cleanup");
        }
    }
}

async fn checkpoint_with_spent_shared_pool(expect_exit_code: i32, expected: TerminalState) {
    let root = temp_root(&format!("checkpoint-pool-{expect_exit_code}"));
    let endpoint =
        Endpoint::start(Arc::new(|_| final_text_body("the answer already exists"))).await;
    let mut cfg = config(&root, 4);
    cfg.loop_config.turn_checkpoints = true;
    cfg.loop_config.request_limit_explicit = true;
    let harness = Harness::open(cfg)
        .expect("harness opens")
        .with_provider(endpoint.provider());
    let turn = "turn:f0-checkpoint-pool";
    let pool = harness
        .tasks()
        .begin_turn(turn, root.join("workspace"), Some(4))
        .unwrap();
    {
        let mut pool = pool.lock().expect("pool");
        assert_eq!(pool.reserve("task:child", 3).expect("grant"), 3);
        for _ in 0..3 {
            pool.charge("task:child").expect("spend from the same pool");
        }
        assert_eq!(pool.available(), Some(1));
    }
    let mut payload = json!({"text": "give the answer"});
    if expect_exit_code >= 0 {
        payload["verification"] = json!({
            "mode": "command",
            "command": if cfg!(windows) { json!(["cmd", "/c", "exit 0"]) }
                       else { json!(["sh", "-c", "exit 0"]) },
            "cwd": pet_kernel::paths::display_path(&root.join("workspace")),
            "expectExitCode": expect_exit_code,
        });
    }
    let report = harness
        .run_once(
            identity(turn),
            "submission:f0-checkpoint-pool",
            &payload,
            control(),
        )
        .await
        .expect("turn settles");
    assert_eq!(pool.lock().expect("pool").available(), Some(0));
    assert_eq!(
        endpoint.requests(),
        1,
        "the checkpoint refusal must not send a POST"
    );
    assert_eq!(report.model_calls, 1);
    assert_eq!(report.request_usage.len(), 1);
    assert_eq!(report.answer, "the answer already exists");
    assert_eq!(report.terminal_state, expected, "{report:?}");
    assert_eq!(
        report.verification_verdict,
        match expect_exit_code {
            0 => Some(pet_kernel::event::Verdict::Verified),
            -1 => None,
            _ => Some(pet_kernel::event::Verdict::Failed),
        }
    );
    let reason = &report.reason_codes[0];
    assert_eq!(
        reason.code,
        if expect_exit_code == 0 {
            "completed_verified"
        } else {
            "budget_user_limit"
        }
    );
    assert!(reason
        .detail
        .as_deref()
        .expect("reason detail")
        .contains("0 left in the pool"));
    drop(harness);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn checkpoint_shared_pool_refusal_is_not_an_ordinary_blocked_decision() {
    checkpoint_with_spent_shared_pool(-1, TerminalState::BudgetExhausted).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn checkpoint_shared_pool_refusal_only_completes_on_a_passing_verifier() {
    checkpoint_with_spent_shared_pool(0, TerminalState::Completed).await;
    checkpoint_with_spent_shared_pool(1, TerminalState::BudgetExhausted).await;
}

/// The shared pool is one ledger: a turn whose stop checkpoint is on still charges its own
/// requests to it, and the durable `task_budget` row says so.
///
/// The wrapper used to be installed only when `LoopConfig::request_limit()` was `Some`.
/// With `--turn-checkpoints` that function answers `None` — the crude request counter is
/// deliberately off in that budget model — so the parent's own requests were charged
/// nowhere: the pool could not refuse one, and the audit row claimed `parentSpent: 0` for
/// a turn that had really spent two requests. The row is the fact this test reads.
#[tokio::test(flavor = "multi_thread")]
async fn a_checkpointed_turns_requests_are_charged_to_the_shared_pool() {
    let root = temp_root("checkpoint-charge");
    let endpoint = Endpoint::start(Arc::new(|body: &Value| {
        if body.to_string().contains("stop checkpoint") {
            return final_text_body("{\"status\":\"done\",\"reason\":\"the answer was given\"}");
        }
        final_text_body("the answer already exists")
    }))
    .await;
    let mut cfg = config(&root, 3);
    cfg.loop_config.turn_checkpoints = true;
    let harness = Harness::open(cfg)
        .expect("harness opens")
        .with_provider(endpoint.provider());
    let turn = "turn:f0-checkpoint-charge";
    let report = harness
        .run_once(
            identity(turn),
            "submission:f0-checkpoint-charge",
            &json!({"text": "give the answer"}),
            control(),
        )
        .await
        .expect("turn settles");

    assert_eq!(
        endpoint.requests(),
        2,
        "one work request and one checkpoint"
    );
    assert_eq!(report.model_calls, 2);
    let budget = budget_row(&harness, turn);
    assert_eq!(
        budget["parentSpent"],
        json!(2),
        "the parent's own requests are the pool's business, checkpoint or not: {budget}"
    );
    assert_eq!(
        budget["workRequestLimit"],
        json!(3),
        "turn_checkpoints no longer suppresses the request ceiling: {budget}"
    );
    assert_eq!(
        budget["poolRequestLimit"],
        json!(4),
        "the pool adds the parent's one wrap-up request: {budget}"
    );
    assert_eq!(
        budget["available"],
        json!(1),
        "three work requests minus two spent: {budget}"
    );
    drop(harness);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn tight_checkpoint_window_sends_no_post_with_or_without_verification() {
    for verified in [false, true] {
        let root = temp_root(&format!("tight-checkpoint-{verified}"));
        let answer = "abcd ".repeat(15_000);
        let response = final_text_body(&answer);
        let endpoint = Endpoint::start(Arc::new(move |_| response.clone())).await;
        let provider = OpenAiCompatProvider::with_key(
            OpenAiCompatConfig::new(
                &endpoint.base_url,
                "loopback-model",
                ModelLimits {
                    context_window: 16_000,
                    max_output_tokens: 8_192,
                },
            ),
            "sk-test-not-a-real-key",
        )
        .expect("provider");
        let mut cfg = config(&root, 4);
        cfg.loop_config.turn_checkpoints = true;
        let harness = Harness::open(cfg)
            .expect("harness opens")
            .with_provider(Arc::new(provider));
        let mut payload = json!({"text": "give the answer"});
        if verified {
            payload["verification"] = json!({
                "mode": "command",
                "command": if cfg!(windows) { json!(["cmd", "/c", "exit 0"]) }
                           else { json!(["sh", "-c", "exit 0"]) },
                "cwd": pet_kernel::paths::display_path(&root.join("workspace")),
            });
        }
        let report = harness
            .run_once(
                identity("turn:f0-tight"),
                "submission:f0-tight",
                &payload,
                control(),
            )
            .await
            .expect("checkpoint window refusal is not a work failure");
        assert_eq!(
            endpoint.requests(),
            1,
            "the local gate sends no checkpoint POST"
        );
        assert_eq!(report.model_calls, 1);
        assert_eq!(report.request_usage.len(), 1);
        assert_eq!(report.answer, answer);
        assert_eq!(
            report.terminal_state,
            if verified {
                TerminalState::Completed
            } else {
                TerminalState::DeliveredUnverified
            }
        );
        assert_eq!(
            report.verification_verdict,
            verified.then_some(pet_kernel::event::Verdict::Verified)
        );
        if !verified {
            assert!(report.terminal_event.payload["pendingItems"]
                .as_array()
                .expect("pending items")
                .iter()
                .any(|item| item
                    .as_str()
                    .is_some_and(|item| item.contains("checkpoint prompt"))));
        }
        drop(harness);
        let _ = std::fs::remove_dir_all(root);
    }
}

/// The shared pool refuses the **next work Round** after this turn already committed a file.
///
/// A budget refusal says one thing: no further model request may be made. It does not say
/// the work on disk is bad. When the submission declared a criterion, the independent
/// verifier still gets its one chance on what exists — the same rule the stop checkpoint
/// and the spend ceilings already follow — and only a pass may call the turn `completed`.
///
/// `expect` is the declared verification: `Some(0)` passes, `Some(1)` fails, `Some(-2)` is a
/// command that cannot run (the verifier reports `Inconclusive` — a verdict, and not a
/// pass), `None` declares none.
async fn work_round_with_spent_shared_pool(expect: Option<i32>, terminal: TerminalState) {
    let root = temp_root(&format!("work-pool-{expect:?}"));
    let endpoint = Endpoint::start(Arc::new(|body: &Value| {
        if offered_tools(body).is_empty() {
            // The one tool-less wrap-up after the pool refused the next work round.
            return final_text_body("handing back what I have");
        }
        if tool_results(body).is_empty() {
            return tool_call_body(
                &wire_name_for(body, "write"),
                &json!({"path": "answer.md", "content": "the work this turn committed"}),
            );
        }
        // The next work round must never be dialled: the pool has nothing left.
        final_text_body("a request that should never have been sent")
    }))
    .await;
    let mut cfg = config(&root, 4);
    // The round under test commits a file: a write needs an interface to ask, and the
    // broker below allows it. The refusal under test is the pool's, which asks nobody.
    cfg.loop_config.interactive = true;
    cfg.loop_config.ui_available = true;
    cfg.loop_config.mode = pet_kernel::ports::PermissionMode::Interactive;
    let harness = Harness::open(cfg)
        .expect("harness opens")
        .with_provider(endpoint.provider());
    let turn = "turn:f0-work-pool";
    let pool = harness
        .tasks()
        .begin_turn(turn, root.join("workspace"), Some(4))
        .unwrap();
    {
        let mut pool = pool.lock().expect("pool");
        assert_eq!(pool.reserve("task:child", 3).expect("grant"), 3);
        for _ in 0..3 {
            pool.charge("task:child").expect("spend from the same pool");
        }
        assert_eq!(
            pool.available(),
            Some(1),
            "one request left, and it is the parent's"
        );
    }
    let mut payload = json!({"text": "write the answer file"});
    let command = match expect {
        Some(0) | Some(1) => Some(json!({
            "mode": "command",
            "command": if cfg!(windows) {
                json!(["cmd", "/c", &format!("exit {}", expect.unwrap())])
            } else {
                json!(["sh", "-c", &format!("exit {}", expect.unwrap())])
            },
            "cwd": pet_kernel::paths::display_path(&root.join("workspace")),
            "expectExitCode": 0,
        })),
        Some(_) => Some(json!({
            "mode": "command",
            "command": ["fs-a-command-that-is-not-on-this-machine"],
            "cwd": pet_kernel::paths::display_path(&root.join("workspace")),
        })),
        None => None,
    };
    if let Some(verification) = command {
        payload["verification"] = verification;
    }
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(pet_loop::ScriptedBroker::new(
            pet_loop::ApprovalDecision::Allow,
        )),
        steering: Arc::new(SharedSteering::new()),
    };
    let report = harness
        .run_once(identity(turn), "submission:f0-work-pool", &payload, control)
        .await
        .expect("the turn settles");

    // The committed work is a real file, and the refused request never left.
    assert_eq!(
        std::fs::read_to_string(root.join("workspace").join("answer.md"))
            .expect("the write round committed a file"),
        "the work this turn committed"
    );
    assert_eq!(
        endpoint.requests(),
        2,
        "the write round and the one tool-less wrap-up; the refused Round sent no POST"
    );
    assert_eq!(
        report.model_calls, 2,
        "the wrap-up is a request; the refused Round is not: {report:?}"
    );
    assert_eq!(report.request_usage.len(), 2);
    assert!(
        report.usage_complete,
        "the one request that ran reported its usage"
    );
    assert!(report.usage_missing_requests.is_empty());
    assert_eq!(pool.lock().expect("pool").available(), Some(0));

    assert_eq!(report.terminal_state, terminal, "{report:?}");
    let codes = report
        .reason_codes
        .iter()
        .map(|code| format!("{}: {}", code.code, code.detail.clone().unwrap_or_default()))
        .collect::<Vec<_>>()
        .join(" | ");
    let expected_code = if expect == Some(0) {
        "completed_verified"
    } else {
        "budget_user_limit"
    };
    assert!(
        report.reason_codes[0].code == expected_code,
        "expected {expected_code}, got {codes}"
    );
    if expect != Some(0) {
        assert!(
            report.reason_codes[0]
                .detail
                .as_deref()
                .unwrap_or_default()
                .contains("0 left in the pool"),
            "the refusal names the pool it came from: {codes}"
        );
    }
    assert_eq!(
        report.verification_verdict,
        match expect {
            Some(0) => Some(pet_kernel::event::Verdict::Verified),
            Some(1) => Some(pet_kernel::event::Verdict::Failed),
            // A command that cannot be started is not a pass and not silence: the
            // verifier ran and reported that it could not judge.
            Some(_) => Some(pet_kernel::event::Verdict::Inconclusive),
            None => None,
        },
        "{report:?}"
    );
    assert_eq!(
        report.verification_id.is_some(),
        expect.is_some(),
        "the id names the attempt that really ran: {report:?}"
    );

    let events = harness
        .store()
        .read_all_events("session:f0-task1", "branch:main")
        .expect("events");
    let evidence = events
        .iter()
        .filter(|event| event.category == pet_kernel::event::Category::VerificationEvidence)
        .count();
    assert_eq!(
        evidence,
        usize::from(expect.is_some()),
        "only a verifier that ran has evidence"
    );
    let delivery = events
        .iter()
        .find(|event| event.category == pet_kernel::event::Category::Delivery)
        .expect("a turn that produced work hands it over");
    let pending = delivery.payload["pendingItems"].as_array();
    if expect == Some(0) {
        // The wrap-up produced words and the verifier passed: the delivery is whole.
        assert_eq!(delivery.payload["partial"], false, "{}", delivery.payload);
        assert!(
            pending.is_none_or(|items| items.is_empty()),
            "{}",
            delivery.payload
        );
    } else {
        let pending = pending.expect("pendingItems");
        assert_eq!(delivery.payload["partial"], true, "{}", delivery.payload);
        assert!(
            !pending.is_empty(),
            "nothing claims the turn is whole: {}",
            delivery.payload
        );
        assert!(
            pending
                .iter()
                .any(|item| item.as_str().is_some_and(|item| item.contains("answer"))),
            "a budget-stopped turn names its draft answer: {pending:?}"
        );
    }
    // No follow-up was invited: the pool's refusal and the one wrap-up are the end of it.
    assert_eq!(harness.tasks().list(turn).len(), 0, "no child was spawned");
    drop(harness);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_pool_refused_work_round_still_lets_the_verifier_complete_the_turn() {
    work_round_with_spent_shared_pool(Some(0), TerminalState::Completed).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn a_pool_refused_work_round_fails_when_the_verifier_does_not_pass() {
    work_round_with_spent_shared_pool(Some(1), TerminalState::BudgetExhausted).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn a_pool_refused_work_round_fails_when_the_verifier_cannot_run() {
    work_round_with_spent_shared_pool(Some(-2), TerminalState::BudgetExhausted).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn a_pool_refused_work_round_without_a_criterion_fails() {
    work_round_with_spent_shared_pool(None, TerminalState::BudgetExhausted).await;
}

/// A shape ceiling and the shared pool can fire on the same turn: the checkpoint the shape
/// trigger asked for is refused before it is sent. Both facts belong in one detail — the
/// pool's refusal and the shape dimension with its observation — because "the task is
/// stuck" and "the budget is spent" call for different next steps, and a reader who sees
/// only one of them acts on half the fact.
async fn progress_trigger_with_spent_shared_pool(verify: bool) {
    let root = temp_root(&format!("shape-pool-{verify}"));
    std::fs::write(root.join("workspace").join("input.txt"), "unchanged").expect("input");
    let endpoint = Endpoint::start(Arc::new(|body: &Value| {
        if offered_tools(body).is_empty() {
            // The turn's one tool-less wrap-up after the pool refused the checkpoint.
            return final_text_body("handing back what I have");
        }
        // The same read, the same bytes, every time: the repeat fingerprint is the point.
        tool_call_body(&wire_name_for(body, "read"), &json!({"path": "input.txt"}))
    }))
    .await;
    let mut cfg = config(&root, 4);
    cfg.loop_config.turn_checkpoints = true;
    cfg.loop_config.request_limit_explicit = true;
    // This scenario pins the shape trigger racing the shared pool; inject the old small
    // repeat ceiling instead of waiting for the default doom-loop fallback.
    cfg.loop_config.progress.max_repeats = 3;
    cfg.loop_config.progress.repeat_warning_thresholds.clear();
    // A read this process is allowed to make: the fixture's default permission mode is
    // non-interactive, which turns every unlisted call into a policy denial.
    cfg.loop_config.mode = pet_kernel::ports::PermissionMode::Interactive;
    cfg.loop_config.interactive = true;
    cfg.loop_config.ui_available = true;
    let harness = Harness::open(cfg)
        .expect("harness opens")
        .with_provider(endpoint.provider());
    let turn = "turn:f0-shape-pool";
    // A child commitment plus three reads fill the work budget without reaching the local cap.
    let pool = harness
        .tasks()
        .begin_turn(turn, root.join("workspace"), Some(4))
        .unwrap();
    {
        let mut pool = pool.lock().unwrap();
        pool.reserve("task:child", 1).unwrap();
        pool.charge("task:child").unwrap();
    }
    assert_eq!(pool.lock().expect("pool").available(), Some(3));
    let mut payload = json!({"text": "read the input until it changes"});
    if verify {
        payload["verification"] = json!({
            "mode": "command",
            "command": if cfg!(windows) { json!(["cmd", "/c", "exit 0"]) }
                       else { json!(["sh", "-c", "exit 0"]) },
            "cwd": pet_kernel::paths::display_path(&root.join("workspace")),
            "expectExitCode": 0,
        });
    }
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(pet_loop::ScriptedBroker::new(
            pet_loop::ApprovalDecision::Allow,
        )),
        steering: Arc::new(SharedSteering::new()),
    };
    let report = harness
        .run_once(
            identity(turn),
            "submission:f0-shape-pool",
            &payload,
            control,
        )
        .await
        .expect("turn settles");

    assert_eq!(
        endpoint.requests(),
        4,
        "the three read rounds and the one tool-less wrap-up; the checkpoint was refused before it was sent"
    );
    assert_eq!(report.model_calls, 4);
    assert_eq!(report.request_usage.len(), 4);
    assert_eq!(pool.lock().expect("pool").available(), Some(0));
    assert_eq!(
        report.terminal_state,
        if verify {
            TerminalState::Completed
        } else {
            TerminalState::BudgetExhausted
        },
        "{report:?}"
    );
    assert_eq!(
        report.reason_codes[0].code,
        if verify {
            "completed_verified"
        } else {
            "budget_user_limit"
        },
        "{:?}",
        report.reason_codes
    );
    let detail = report.reason_codes[0].detail.as_deref().unwrap_or_default();
    assert!(
        detail.contains("0 left in the pool"),
        "the pool's own reason survives: {detail}"
    );
    assert!(
        detail.contains("budget_repeat_fingerprint"),
        "the shape dimension that fired is named: {detail}"
    );
    assert!(
        detail.contains("the same tool call with the same arguments was repeated 3 times"),
        "the shape's own observation survives beside it: {detail}"
    );
    if verify {
        assert_eq!(
            report.verification_verdict,
            Some(pet_kernel::event::Verdict::Verified),
            "{report:?}"
        );
    }
    drop(harness);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_progress_trigger_and_a_pool_refusal_share_one_detail() {
    progress_trigger_with_spent_shared_pool(false).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn a_pool_refused_progress_checkpoint_still_completes_on_a_passing_verifier() {
    progress_trigger_with_spent_shared_pool(true).await;
}

async fn submit_shape_turn(harness: &Arc<Harness>, scope: &Identity, payload: &Value) -> String {
    use tokio::io::AsyncBufReadExt;
    let (server_side, client) = tokio::io::duplex(256 * 1024);
    let server = harness.server();
    let task = tokio::spawn(async move { pet_rpc::serve_stream(server, server_side).await });
    let mut client = tokio::io::BufReader::new(client);
    let turn = tokio::time::timeout(std::time::Duration::from_secs(30), async {
        let calls = [
            ("hello", json!({"protocolVersion":"ipc/1","minProtocolVersion":"ipc/1","clientKind":"test","clientVersion":"1","features":[],"transport":"windows-named-pipe"})),
            ("session.attach", json!({"identity":scope.to_value(),"cursor":{"mode":"live_only","instanceId":scope.instance_id,"instanceEpoch":scope.instance_epoch,"sequence":0},"subscription":{"wantDisplay":false,"streams":[],"wantDiagnostics":false}})),
            ("session.submit", json!({"identity":scope.to_value(),"submission":{"submissionId":"submission:shape","payload":payload}})),
        ];
        for (id, (method, params)) in calls.into_iter().enumerate() {
            let request = json!({"jsonrpc":"2.0","id":id,"method":method,"params":params});
            client.write_all(format!("{request}\n").as_bytes()).await.unwrap();
            loop {
                let mut line = String::new();
                assert_ne!(client.read_line(&mut line).await.unwrap(), 0);
                let message: Value = serde_json::from_str(&line).unwrap();
                if message.get("id") == Some(&json!(id)) {
                    assert!(message.get("error").is_none(), "{method}: {message}");
                    break;
                }
            }
        }
        // Wait on the fact this helper is about — the branch's own terminal — with the
        // single-row read the store keeps for it. Re-reading every event of the branch on
        // each tick decoded the whole log O(turn length) at 50 Hz, competing with the turn
        // under test; it made a 15-second turn take ~28 seconds and lose the 30-second
        // guard under load.
        let mut poll = tokio::time::interval(std::time::Duration::from_millis(20));
        loop {
            poll.tick().await;
            if let Some(event) = harness
                .store()
                .read_turn_terminal(&scope.session_id, &scope.branch_id, None)
                .unwrap()
            {
                break event.identity.turn_id.expect("terminal owner");
            }
        }
    })
    .await
    .expect("asynchronous turn settles");
    task.abort();
    turn
}

async fn long_shape_turn_uses_the_shared_meter(async_submit: bool) {
    use pet_kernel::event::Category;
    let root = temp_root(&format!("shape-long-{async_submit}"));
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("input.txt"), "unchanged").unwrap();
    for n in 0..40 {
        std::fs::write(workspace.join(format!("item-{n}.txt")), n.to_string()).unwrap();
    }
    let step = AtomicUsize::new(0);
    let endpoint = Endpoint::start(Arc::new(move |body| {
        let index = step.fetch_add(1, Ordering::SeqCst);
        let read = |path: Value| {
            let name = pet_providers::openai::wire_tool_name("fs.read");
            assert!(offered_tools(body).contains(&name), "fs.read not offered at {index}");
            tool_call_body(&name, &json!({"path":path}))
        };
        match index {
            0 => final_text_body("The remaining files have not yet been checked."),
            1 => final_text_body(r#"{"status":"continue","reason":"files remain","next_step":"inspect the files"}"#),
            2..=5 => read(json!("input.txt")),
            6 => final_text_body(r#"{"status":"continue","reason":"same bytes","next_step":"inspect the other files"}"#),
            7..=46 => read(json!(format!("item-{}.txt", index-7))),
            47 => final_text_body("Read all 40 remaining files."),
            48 => final_text_body(r#"{"status":"done","reason":"all files checked"}"#),
            _ => panic!("unexpected request {index}"),
        }.replace("call_f0", &format!("call_shape_{index}"))
    })).await;
    // The 49 requests below are the whole turn; state a ceiling with headroom so the
    // final checkpoint decision lands inside it and the finite pool limit is real.
    let mut cfg = config(&root, 64);
    cfg.loop_config.turn_checkpoints = true;
    // The scripted turn expects the checkpoint before the 40 distinct reads once the same
    // unchanged input was read four times; inject the small repeat ceiling for that gate.
    cfg.loop_config.progress.max_repeats = 3;
    cfg.loop_config.progress.repeat_warning_thresholds.clear();
    cfg.loop_config.interactive = true;
    cfg.loop_config.ui_available = true;
    cfg.loop_config.mode = pet_kernel::ports::PermissionMode::Interactive;
    let harness = Arc::new(
        Harness::open(cfg)
            .unwrap()
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(endpoint.provider()),
    );
    let scope = identity("turn:shape");
    let payload = json!({"text":"Inspect all the files in the workspace."});
    let turn = if async_submit {
        let mut scope = scope.clone();
        scope.turn_id = None;
        submit_shape_turn(&harness, &scope, &payload).await
    } else {
        let allow = TurnControl {
            approvals: Arc::new(pet_loop::ScriptedBroker::new(
                pet_loop::ApprovalDecision::Allow,
            )),
            ..control()
        };
        let report = harness
            .run_once(scope.clone(), "submission:shape", &payload, allow)
            .await
            .unwrap();
        assert_eq!(report.request_usage.len(), endpoint.requests());
        "turn:shape".to_owned()
    };
    let budget = wait_for_budget_row(&harness, &turn).await;
    let bodies = endpoint.bodies();
    assert_eq!(bodies.len(), 49, "POST count; task budget: {budget}");
    assert_eq!(endpoint.requests(), 49);
    for index in [1, 6, 48] {
        assert!(
            offered_tools(&bodies[index]).is_empty(),
            "checkpoint {index}"
        );
        assert!(bodies[index]["messages"]
            .to_string()
            .contains("Checkpoint trigger:"));
    }
    assert!(bodies[7]["messages"]
        .to_string()
        .contains("Next step: inspect the other files"));
    let events = harness
        .store()
        .read_all_events(&scope.session_id, &scope.branch_id)
        .unwrap();
    assert_eq!(
        events
            .iter()
            .filter(|e| e.category == Category::ToolResult)
            .count(),
        44
    );
    let terminals: Vec<_> = events
        .iter()
        .filter(|e| e.category == Category::TurnTerminal)
        .collect();
    assert_eq!(terminals.len(), 1);
    assert_eq!(
        terminals[0].payload["terminalState"],
        "delivered_unverified"
    );
    assert_eq!(budget["parentSpent"], 49);
    assert_eq!(budget["spent"], 49);
    assert_eq!(budget["spentByChild"], json!({}));
    assert_eq!(budget["workRequestLimit"], json!(64), "{budget}");
    assert_eq!(budget["poolRequestLimit"], json!(65), "{budget}");
    assert_eq!(
        budget["available"],
        json!(15),
        "49 of the 64 work requests were spent: {budget}"
    );
    drop(harness);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn long_shape_run_once() {
    long_shape_turn_uses_the_shared_meter(false).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn long_shape_async_submit() {
    long_shape_turn_uses_the_shared_meter(true).await;
}

#[test]
fn request_policy_is_per_owner_and_audit_survives_reopen() {
    let root = temp_root("budget-reopen");
    let workspace = root.join("workspace");
    {
        let harness = Harness::open(config(&root, 32)).unwrap();
        let tasks = harness.tasks();
        let unlimited = tasks.begin_turn("turn:open", &workspace, None).unwrap();
        assert!(Arc::ptr_eq(
            &unlimited,
            &tasks.begin_turn("turn:open", &workspace, None).unwrap()
        ));
        assert!(tasks.begin_turn("turn:open", &workspace, Some(32)).is_err());
        assert!(tasks
            .begin_turn("turn:overflow", &workspace, Some(u64::MAX))
            .is_err());
        let finite = tasks
            .begin_turn("turn:finite", &workspace, Some(32))
            .unwrap();
        {
            let mut unlimited = unlimited.lock().unwrap();
            assert_eq!(unlimited.reserve("task:held", 32).unwrap(), 32);
            for _ in 0..49 {
                unlimited.charge_parent().unwrap();
            }
            unlimited.charge("task:held").unwrap();
            assert_eq!(unlimited.refund("task:held"), 31);
            assert_eq!(unlimited.refund("task:held"), 0);
        }
        {
            let mut finite = finite.lock().unwrap();
            assert_eq!(finite.reserve("task:held", 99).unwrap(), 32);
            assert!(finite.charge_parent().is_err());
            finite.charge("task:held").unwrap();
            assert_eq!(finite.refund("task:held"), 31);
            finite.charge_parent().unwrap();
        }
        for (turn, mode) in [("turn:open", "unbounded"), ("turn:finite", "finite")] {
            assert_eq!(tasks.tree(turn)["budgetMode"], mode);
            assert!(tasks.end_turn(turn).audit_error.is_none());
        }
        harness
            .store()
            .audit(
                "task_budget",
                json!({
                    "turnId":"turn:old", "workRequestLimit":32, "poolRequestLimit":33,
                    "spent":1, "available":32, "spentByChild":{"task:old":1}
                }),
            )
            .unwrap();
    }
    let harness = Harness::open(config(&root, 1)).unwrap();
    let tasks = harness.tasks();
    let unlimited = tasks.tree("turn:open");
    assert_eq!(unlimited["budgetMode"], "unbounded");
    assert_eq!(unlimited["ledger"]["spent"], 50);
    assert_eq!(unlimited["ledger"]["parentSpent"], 49);
    assert!(unlimited["available"].is_null());
    assert_eq!(unlimited["reservedRequestsTotal"], json!(0));
    assert!(
        unlimited["pendingChildren"].is_null() && unlimited["queuedChildren"].is_null(),
        "the durable projection reports no live duty counts instead of zero: {unlimited}"
    );
    let finite = tasks.tree("turn:finite");
    assert_eq!(finite["budgetMode"], "finite");
    assert_eq!(finite["workRequestLimit"], 32);
    assert_eq!(finite["poolRequestLimit"], 33);
    assert_eq!(finite["available"], 30);
    assert_eq!(finite["reservedRequestsTotal"], json!(0));
    let legacy = tasks.tree("turn:old");
    assert_eq!(legacy["budgetMode"], "finite");
    assert_eq!(legacy["available"], 32);
    assert!(legacy["ledger"]["parentSpent"].is_null());
    let unknown = tasks.tree("turn:missing");
    assert_eq!(unknown["budgetMode"], "unknown");
    assert!(unknown["ledger"].is_null());
    assert!(
        unknown["reservedRequestsTotal"].is_null(),
        "no ledger means the reservation total is unknown, not zero: {unknown}"
    );
    assert!(
        unknown["pendingChildren"].is_null() && unknown["queuedChildren"].is_null(),
        "a turn this process does not hold has no live duty counts: {unknown}"
    );
    drop(tasks);
    drop(harness);
    std::fs::remove_dir_all(root).unwrap();
}

fn dispatch_reply(code: u16) -> String {
    match code {
        200 => final_text_body("the answer"),
        307 | 308 => format!("HTTP/1.1 {code} Redirect\r\nLocation: /moved\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"),
        503 => "HTTP/1.1 503 Unavailable\r\nRetry-After: 0\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".to_owned(),
        _ => unreachable!(),
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn parent_pool_and_usage_count_each_retry_and_redirect() {
    for (index, (replies, cap, count, answered)) in [
        (vec![503, 200], 5, 2, true),
        (vec![307, 200], 5, 2, true),
        (vec![308, 200], 5, 2, true),
        (vec![503, 307, 200], 5, 3, true),
        (vec![307, 200], 1, 1, false),
        (vec![503, 307, 200], 2, 2, false),
    ]
    .into_iter()
    .enumerate()
    {
        let sequence = AtomicUsize::new(0);
        let endpoint = Endpoint::start(Arc::new(move |_| {
            dispatch_reply(replies[sequence.fetch_add(1, Ordering::SeqCst)])
        }))
        .await;
        let root = temp_root(&format!("parent-dispatch-{index}"));
        let harness = Harness::open(config(&root, cap))
            .unwrap()
            .with_provider(endpoint.provider());
        let turn = "turn:parent-dispatch";
        let report = harness
            .run_once(
                identity(turn),
                "submission:parent-dispatch",
                &json!({"text":"give an answer"}),
                control(),
            )
            .await
            .unwrap();
        assert_eq!(endpoint.bodies().len(), count);
        assert_eq!(endpoint.requests(), count);
        assert_eq!(report.model_calls, count as u64);
        assert_eq!(report.request_usage.len(), count);
        assert_eq!(budget_row(&harness, turn)["parentSpent"], count);
        for (index, row) in report.request_usage.iter().enumerate() {
            assert_eq!(row.request_id, report.request_usage[0].request_id);
            assert_eq!(row.attempt, index as u32 + 1);
            assert_eq!(row.usage.is_measured(), answered && index + 1 == count);
        }
        drop(harness);
        let _ = std::fs::remove_dir_all(root);
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn child_pool_counts_each_retry_and_redirect() {
    for (index, (replies, child_spend, pool_limit)) in [
        (vec![503, 200], 2, 8),
        (vec![307, 200], 2, 8),
        (vec![308, 200], 2, 8),
        (vec![503, 307, 200], 3, 8),
        (vec![503, 307, 200], 2, 4),
    ]
    .into_iter()
    .enumerate()
    {
        let child_sequence = AtomicUsize::new(0);
        let parent_second_post = Gate::new();
        let store_slot: Arc<OnceLock<pet_store::Store>> = Arc::new(OnceLock::new());
        let handler_slot = Arc::clone(&store_slot);
        let endpoint = Endpoint::start(Arc::new(move |body| {
            if !offers_tasks(body) {
                let code = replies[child_sequence.fetch_add(1, Ordering::SeqCst)];
                if pool_limit == 4 && code == 307 {
                    parent_second_post.wait(15);
                }
                return dispatch_reply(code);
            }
            if !tool_results(body).is_empty() {
                parent_second_post.release();
                wait_until_child_result_recorded(&handler_slot, "turn:child-dispatch");
                return final_text_body("delegated");
            }
            tool_call_body(
                &wire_name_for(body, "spawn"),
                &json!({
                    "task":"read notes.txt", "workspaceMode":"read_only", "detach":true,
                    "budget":{"modelRequests":child_spend},
                }),
            )
        }))
        .await;
        let root = temp_root(&format!("child-dispatch-{index}"));
        let harness = Harness::open(config(&root, pool_limit))
            .unwrap()
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(endpoint.provider());
        enable_detached_children(&harness);
        store_slot
            .set(harness.store().clone())
            .expect("the store slot is set once");
        let turn = "turn:child-dispatch";
        let report = harness
            .run_once(
                identity(turn),
                "submission:child-dispatch",
                &json!({"text":"delegate the reading"}),
                control(),
            )
            .await
            .unwrap();
        let budget = wait_for_budget_row(&harness, turn).await;
        // The folded child result invalidates the pre-result answer. With room the parent
        // writes the folded answer directly; with a spent pool one no-tool wrap-up replaces
        // the stale draft and is reported separately from work requests.
        let parent_calls: u64 = 3;
        assert_eq!(
            report.model_calls, parent_calls,
            "the spawn, the answer, and (pool permitting) the answer that folded the child's result: {report:?}"
        );
        assert_eq!(budget["parentSpent"], json!(parent_calls));
        assert_eq!(
            budget["spentByChild"].as_object().unwrap().values().next(),
            Some(&json!(child_spend))
        );
        assert_eq!(budget["spent"], json!(child_spend as u64 + parent_calls));
        use pet_harness::tasks::model::namespaced_child_id;
        let task_id = budget["spentByChild"]
            .as_object()
            .unwrap()
            .keys()
            .next()
            .unwrap();
        let session = namespaced_child_id("session", &identity(turn).session_id, task_id);
        let branch = namespaced_child_id("branch", &session, task_id);
        let events = harness.store().read_all_events(&session, &branch).unwrap();
        let terminal = events
            .iter()
            .find(|event| event.category == pet_kernel::event::Category::TurnTerminal)
            .expect("child turn terminal");
        let rows = terminal.payload["usage"]["requests"]
            .as_array()
            .expect("child usage rows");
        assert_eq!(rows.len(), child_spend);
        if pool_limit == 4 {
            assert!(terminal.payload.to_string().contains("child budget:"));
            assert_eq!(
                rows.last().unwrap()["missing"]["reason"],
                "http_error_no_body"
            );
        }
        for (index, row) in rows.iter().enumerate() {
            assert_eq!(row["attempt"], index + 1);
            assert_eq!(row["requestId"], rows[0]["requestId"]);
            assert_eq!(row["epochId"], rows[0]["epochId"]);
        }
        assert_eq!(endpoint.bodies().len(), child_spend + parent_calls as usize);
        assert_eq!(endpoint.requests(), child_spend + parent_calls as usize);
        drop(harness);
        let _ = std::fs::remove_dir_all(root);
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn parent_pool_refusal_after_a_redirect_preserves_the_first_usage_row() {
    let root = temp_root("parent-redirect-refusal");
    let endpoint = Endpoint::start(Arc::new(|_| dispatch_reply(307))).await;
    let harness = Harness::open(config(&root, 4))
        .unwrap()
        .with_provider(endpoint.provider());
    let turn = "turn:parent-redirect-refusal";
    let pool = harness
        .tasks()
        .begin_turn(turn, root.join("workspace"), Some(4))
        .unwrap();
    assert_eq!(pool.lock().unwrap().reserve("task:held", 3).unwrap(), 3);
    let report = harness
        .run_once(
            identity(turn),
            "submission:parent-redirect-refusal",
            &json!({"text":"give an answer"}),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(endpoint.requests(), 1);
    assert_eq!(report.model_calls, 1);
    assert_eq!(report.request_usage.len(), 1);
    let row = &report.request_usage[0];
    assert_eq!(row.attempt, 1);
    assert!(row.reserved.is_some());
    assert_eq!(
        row.usage.missing.as_ref().unwrap().reason,
        "http_error_no_body"
    );
    assert_eq!(budget_row(&harness, turn)["parentSpent"], 1);
    assert_eq!(report.terminal_state, TerminalState::BudgetExhausted);
    assert!(report
        .reason_codes
        .iter()
        .any(|code| code.code == "budget_user_limit"));
    let snapshot_ref = report
        .terminal_event
        .payload
        .get("budgetSnapshotRef")
        .filter(|value| !value.is_null())
        .expect("the refusal under an explicit request ceiling names a snapshot");
    let digest = snapshot_ref["digest"].as_str().expect("snapshot digest");
    let snapshot: Value =
        serde_json::from_slice(&harness.store().get_blob(digest).expect("snapshot blob"))
            .expect("snapshot JSON");
    assert_eq!(
        snapshot["budgetMeasurement"]["trigger"]["dimension"],
        json!("model_requests")
    );
    drop(harness);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn parent_stop_before_adapter_does_not_book_a_post() {
    use pet_kernel::ports::{DispatchAccounting, ModelCapabilities, Provider};
    struct StopAtCapabilities {
        endpoint: Arc<OpenAiCompatProvider>,
        cancel: CancelToken,
        calls: AtomicUsize,
        stop_at: usize,
    }
    impl Provider for StopAtCapabilities {
        fn provider_id(&self) -> &str {
            self.endpoint.provider_id()
        }
        fn default_model_id(&self) -> &str {
            self.endpoint.default_model_id()
        }
        fn model_capabilities(&self) -> Option<ModelCapabilities> {
            self.endpoint.model_capabilities()
        }
        fn model_limits(&self) -> Option<ModelLimits> {
            if self.calls.fetch_add(1, Ordering::SeqCst) == self.stop_at {
                self.cancel.cancel("test", "2026-01-01T00:00:00Z");
            }
            self.endpoint.model_limits()
        }
        fn dispatch_accounting(&self) -> DispatchAccounting {
            DispatchAccounting::PerDispatch
        }
        fn stream<'a>(
            &'a self,
            request: pet_kernel::ports::ProviderRequest,
            sink: &'a mut dyn pet_kernel::ports::ProviderSink,
            cancel: CancelToken,
        ) -> BoxFut<'a, Result<pet_kernel::ports::ProviderOutcome, pet_kernel::ports::ProviderError>>
        {
            self.endpoint.stream(request, sink, cancel)
        }
    }
    let mut cancelled = 0;
    for stop_at in 0..8 {
        let endpoint = Endpoint::start(Arc::new(|_| dispatch_reply(200))).await;
        let root = temp_root(&format!("stop-before-adapter-{stop_at}"));
        let control = control();
        let provider = Arc::new(StopAtCapabilities {
            endpoint: endpoint.provider(),
            cancel: control.cancel.clone(),
            calls: AtomicUsize::new(0),
            stop_at,
        });
        let harness = Harness::open(config(&root, 4))
            .unwrap()
            .with_provider(provider);
        let turn = "turn:stop-before-adapter";
        let report = harness
            .run_once(
                identity(turn),
                "submission:stop-before-adapter",
                &json!({"text":"hello"}),
                control,
            )
            .await
            .unwrap();
        if report.terminal_state == TerminalState::Cancelled && endpoint.requests() == 0 {
            cancelled += 1;
            assert_eq!(report.model_calls, 0, "stop_at={stop_at}");
            assert!(report.request_usage.is_empty());
            assert_eq!(budget_row(&harness, turn)["parentSpent"], 0);
        }
        drop(harness);
        let _ = std::fs::remove_dir_all(root);
    }
    assert!(cancelled > 0);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn goal_redirect_charges_real_turn_pool_not_extra_goal_work() {
    use pet_harness::goals::{AcceptanceSpec, GoalBudget, GoalRecord, GoalService};
    let sequence = AtomicUsize::new(0);
    let endpoint = Endpoint::start(Arc::new(move |_| {
        dispatch_reply(if sequence.fetch_add(1, Ordering::SeqCst) == 0 {
            307
        } else {
            200
        })
    }))
    .await;
    let root = temp_root("goal-redirect-accounting");
    let mut config = config(&root, 4);
    config.workspace_id = "workspace:goal-redirect".into();
    let harness = Harness::open(config)
        .unwrap()
        .with_provider(endpoint.provider());
    let acceptance: AcceptanceSpec = serde_json::from_value(json!({"mode":"all","criteria":[{"id":"criterion:one","statement":"approve","kind":"manual","required":true,"evidence":{},"independence":"user_attested"}]})).unwrap();
    let goal = GoalRecord::create(
        "goal:redirect",
        "test goal",
        "workspace:goal-redirect",
        "config:test",
        acceptance,
        GoalBudget {
            max_work_requests: Some(1),
            ..GoalBudget::default()
        },
        true,
    )
    .unwrap();
    GoalService::new(harness.store().clone())
        .save(goal, None, "mutation:create")
        .unwrap();
    let identity = harness.instance_identity();
    let goal = harness
        .run_goal("goal:redirect", identity.clone(), CancelToken::new())
        .await
        .unwrap();
    let turn = goal.last_turn_id.unwrap();
    assert_eq!(goal.budget_spent.work_requests, 1);
    assert_eq!(endpoint.requests(), 2);
    let terminal = harness
        .store()
        .read_turn_terminal(&identity.session_id, &identity.branch_id, Some(&turn))
        .unwrap()
        .unwrap();
    assert_eq!(
        terminal.payload["usage"]["requests"]
            .as_array()
            .unwrap()
            .len(),
        2
    );
    assert_eq!(budget_row(&harness, &turn)["parentSpent"], 2);
}

static DEADLINE_PREPARED: AtomicUsize = AtomicUsize::new(0);

/// Attempt 1 carries a reviewed slot of 13 tokens; the measured second attempt carries
/// none. The first row's prompt charge must keep the 13 through the refused settlement and
/// the retry.
fn stage_first_attempt_delta(_request: &mut pet_kernel::ports::ProviderRequest) -> bool {
    // Every attempt of this fixture carries a reviewed slot of 2000 tokens. Each frame's
    // snapshot row charges it, so a lost delta shows as a composition without it.
    pet_kernel::ports::AttemptLedger::stage_delta(2_000);
    false
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn child_hard_deadline_persists_committed_redirect_frames() {
    for fault in ["append", "projection"] {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let (child_post, posted) = tokio::sync::oneshot::channel();
        let server = tokio::spawn(async move {
            let mut child_post = Some(child_post);
            let mut child_requests = 0;
            let mut hanging = None;
            loop {
                let (stream, _) = listener.accept().await.unwrap();
                let (stream, raw) = read_request(stream).await.unwrap();
                let body: Value = serde_json::from_str(&raw).unwrap();
                if !offers_tasks(&body) {
                    child_requests += 1;
                    if child_requests == 1 {
                        respond(stream, &dispatch_reply(307)).await;
                    } else {
                        let mut stream = stream;
                        let body = sse(
                            &json!({"choices":[],"usage":{"prompt_tokens":25,"completion_tokens":9,"total_tokens":34}}),
                        );
                        let head = format!(
                            "HTTP/1.1 200 OK
Content-Type: text/event-stream
Content-Length: {}

",
                            body.len() + 100
                        );
                        stream.write_all(head.as_bytes()).await.unwrap();
                        stream.write_all(body.as_bytes()).await.unwrap();
                        assert!(hanging.replace(stream).is_none());
                        child_post.take().unwrap().send(()).unwrap();
                    }
                } else if tool_results(&body).is_empty() {
                    respond(stream, &tool_call_body(&wire_name_for(&body, "spawn"), &json!({"task":"read notes.txt","workspaceMode":"read_only","detach":true,"budget":{"modelRequests": 2, "wallClockMs": 3000}}))).await;
                } else {
                    respond(stream, &final_text_body("delegated")).await;
                }
            }
        });
        let root = temp_root("child-hard-accounting");
        let config = config(&root, 6);
        DEADLINE_PREPARED.store(0, Ordering::SeqCst);
        let provider = OpenAiCompatProvider::with_key(
            OpenAiCompatConfig::new(
                &format!("http://{addr}"),
                "loopback-model",
                ModelLimits {
                    context_window: 131_072,
                    max_output_tokens: 8192,
                },
            ),
            "sk-test-not-a-real-key",
        )
        .unwrap()
        .with_request_refresh(stage_first_attempt_delta);
        let harness = Harness::open(config)
            .unwrap()
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(Arc::new(provider));
        enable_detached_children(&harness);
        let turn = "turn:child-hard-accounting";
        let db =
            rusqlite::Connection::open(harness.store().root().join("harness.sqlite3")).unwrap();
        let trigger = match fault {
        "append" => "CREATE TRIGGER fail_child_terminal BEFORE INSERT ON events WHEN NEW.category = 'turn_terminal' AND NEW.turn_id != 'turn:child-hard-accounting' BEGIN SELECT RAISE(FAIL, 'test child terminal append'); END;",
        "projection" => "CREATE TRIGGER fail_child_terminal BEFORE UPDATE OF terminal_state ON turns WHEN NEW.turn_id != 'turn:child-hard-accounting' BEGIN SELECT RAISE(FAIL, 'test child terminal projection'); END;",
        _ => unreachable!(),
    };
        db.execute_batch(trigger).unwrap();
        let parent = harness.clone();
        let run = tokio::spawn(async move {
            parent
                .run_once(
                    identity(turn),
                    "submission:child-hard-accounting",
                    &json!({"text":"delegate"}),
                    control(),
                )
                .await
                .unwrap()
        });
        tokio::time::timeout(std::time::Duration::from_secs(8), posted)
            .await
            .expect("child reached B")
            .unwrap();
        run.await.unwrap();
        let tasks = harness.tasks();
        let task_id = tasks.list(turn).into_iter().next().unwrap().task_id;
        tokio::time::timeout(std::time::Duration::from_secs(8), async {
            loop {
                if tasks.settlement_failure(&task_id).is_some()
                    || tasks
                        .list(turn)
                        .iter()
                        .any(|child| child.phase.is_terminal())
                {
                    break;
                }
                tokio::time::sleep(std::time::Duration::from_millis(10)).await;
            }
        })
        .await
        .unwrap();
        assert!(
            tasks.settlement_failure(&task_id).is_some(),
            "{fault}: child result published without its turn"
        );
        assert!(!tasks.list(turn)[0].phase.is_terminal());
        let session = pet_harness::tasks::model::namespaced_child_id(
            "session",
            &identity(turn).session_id,
            &task_id,
        );
        let branch = pet_harness::tasks::model::namespaced_child_id("branch", &session, &task_id);
        let child_turn = pet_harness::tasks::model::namespaced_child_id("turn", &session, &task_id);
        let before = harness
            .store()
            .durable_turn_terminal(&session, &branch, &child_turn)
            .unwrap();
        assert_eq!(before.is_some(), fault == "projection");
        assert!(harness
            .store()
            .turn(&child_turn)
            .unwrap()
            .unwrap()
            .terminal_state
            .is_none());
        db.execute_batch("DROP TRIGGER fail_child_terminal")
            .unwrap();
        assert_eq!(tasks.retry_pending_settlements(turn), 1);
        assert_eq!(tasks.retry_pending_settlements(turn), 0);
        let budget = wait_for_budget_row(&harness, turn).await;
        let (task, spent) = budget["spentByChild"]
            .as_object()
            .unwrap()
            .iter()
            .next()
            .unwrap();
        assert_eq!(spent, &json!(2));
        use pet_harness::tasks::model::namespaced_child_id;
        let session = namespaced_child_id("session", &identity(turn).session_id, task);
        let branch = namespaced_child_id("branch", &session, task);
        let terminals: Vec<_> = harness
            .store()
            .read_all_events(&session, &branch)
            .unwrap()
            .into_iter()
            .filter(|e| e.category == pet_kernel::event::Category::TurnTerminal)
            .collect();
        assert_eq!(terminals.len(), 1);
        assert!(terminals[0].payload["reasonCodes"]
            .to_string()
            .contains("budget_wall_clock"));
        let projection = harness.store().turn(&child_turn).unwrap().unwrap();
        assert_eq!(
            projection.terminal_state.as_deref(),
            Some("budget_exhausted")
        );
        assert_eq!(terminals[0].payload["terminalState"], "budget_exhausted");
        let snapshot_ref = &terminals[0].payload["budgetSnapshotRef"];
        let digest = snapshot_ref["digest"].as_str().unwrap();
        let snapshot: Value =
            serde_json::from_slice(&harness.store().get_blob(digest).unwrap()).unwrap();
        let measurement = &snapshot["budgetMeasurement"];
        assert_eq!(measurement["trigger"]["limit"], 3000);
        assert_eq!(measurement["measured"]["modelRequests"]["used"], 2);
        assert_eq!(
            measurement["measured"]["tokens"]["measured"],
            terminals[0].payload["usage"]["requests"][1]["totalTokens"]
        );
        if let Some(before) = before {
            assert_eq!(&before.payload["budgetSnapshotRef"], snapshot_ref);
            assert_eq!(before.event_id, terminals[0].event_id);
            assert_eq!(before.payload["usage"], terminals[0].payload["usage"]);
        }
        let rows = terminals[0].payload["usage"]["requests"]
            .as_array()
            .unwrap();
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0]["attempt"], 1);
        assert_eq!(rows[0]["missing"]["reason"], "http_error_no_body");
        let composed = rows[0]["contextComposition"]["estimatedInputTokens"]
            .as_u64()
            .unwrap_or(0);
        let extra = rows[0]["contextComposition"]["extraTokens"]
            .as_u64()
            .unwrap_or(0);
        assert!(
            extra >= 2_000,
            "{fault}: the reviewed slot's 2000-token delta is in the row: {}",
            rows[0]["contextComposition"]
        );
        let fixed = rows[0]["contextComposition"]["systemPromptTokens"]
            .as_u64()
            .unwrap_or(0)
            + rows[0]["contextComposition"]["toolSchemaTokens"]
                .as_u64()
                .unwrap_or(0);
        assert!(
            composed >= fixed + extra,
            "{fault}: the prompt charge grew with the delta (fixed {fixed} + delta {extra}): {}",
            rows[0]["contextComposition"]
        );
        assert_eq!(rows[1]["attempt"], 2);
        assert_eq!(rows[1]["inputTokens"], 25);
        let results = harness
            .store()
            .task_results(&identity(turn).turn_id.clone().unwrap())
            .unwrap();
        assert_eq!(
            results.iter().filter(|row| row.task_id == *task).count(),
            1,
            "{fault}: exactly one task result was written"
        );
        server.abort();
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn parent_stop_and_watchdog_keep_last_redirect_usage_once() {
    struct StopAfterUsage {
        cancel: CancelToken,
    }
    impl pet_loop::DisplaySink for StopAfterUsage {
        fn display(&self, update: pet_loop::DisplayUpdate<'_>) {
            if update.delta == "observed" {
                self.cancel.cancel("user_stop", "2026-01-01T00:00:00Z");
            }
        }
        fn diagnostic(&self, _: &Identity, _: &str, _: &str) {}
        fn durable(&self, _: &pet_kernel::event::EventEnvelope) {}
    }
    for stop in [true, false] {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let (a, _) = listener.accept().await.unwrap();
            let (a, _) = read_request(a).await.unwrap();
            respond(a, &dispatch_reply(307)).await;
            let (b, _) = listener.accept().await.unwrap();
            let (mut b, _) = read_request(b).await.unwrap();
            let body = sse(
                &json!({"choices":[{"index":0,"delta":{"content":"observed"}}],"usage":{"prompt_tokens":25,"completion_tokens":9,"total_tokens":34}}),
            );
            let head = format!("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n", body.len() + 100);
            b.write_all(head.as_bytes()).await.unwrap();
            b.write_all(body.as_bytes()).await.unwrap();
            let mut closed = [0];
            let _ = b.read(&mut closed).await;
        });
        let root = temp_root(&format!("observed-redirect-{stop}"));
        let mut config = config(&root, 4);
        config.loop_config.stream_idle_enabled = true;
        config.loop_config.stream_idle = pet_loop::StreamIdlePolicy {
            first_response_ms: 10_000,
            mid_stream_ms: 100,
            mid_stream_grace_ms: 100,
            thinking_ms: 10_000,
        };
        let provider = OpenAiCompatProvider::with_key(
            OpenAiCompatConfig::new(
                &format!("http://{addr}"),
                "loopback-model",
                ModelLimits {
                    context_window: 131_072,
                    max_output_tokens: 8192,
                },
            ),
            "sk-test-not-a-real-key",
        )
        .unwrap();
        let harness = Harness::open(config)
            .unwrap()
            .with_provider(Arc::new(provider));
        let mut control = control();
        if stop {
            control.display = Arc::new(StopAfterUsage {
                cancel: control.cancel.clone(),
            });
        }
        let turn = "turn:observed-redirect";
        let report = tokio::time::timeout(
            std::time::Duration::from_secs(15),
            harness.run_once(
                identity(turn),
                "submission:observed-redirect",
                &json!({"text":"hello"}),
                control,
            ),
        )
        .await
        .unwrap()
        .unwrap();
        assert_eq!(report.model_calls, 2);
        assert_eq!(budget_row(&harness, turn)["parentSpent"], 2);
        let rows = report.request_usage;
        assert_eq!(rows.len(), 2);
        assert_eq!(rows[0].attempt, 1);
        assert_eq!(
            rows[0].usage.missing.as_ref().unwrap().reason,
            "http_error_no_body"
        );
        assert!(rows[0].reserved.is_some());
        assert_eq!(rows[1].attempt, 2);
        assert!(rows[1].usage.is_measured());
        assert_eq!(rows[1].usage.total(), 34);
        server.abort();
    }
}
