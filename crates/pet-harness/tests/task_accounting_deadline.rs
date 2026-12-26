//! Accounting at the boundaries of one turn: a stop that lands before dispatch, a legacy
//! provider whose single invocation is cut by the child's hard deadline, a real goal
//! continuation that is charged in two units, and a child deadline that fires before its
//! first byte.
//!
//! Every assertion here is about what the wire saw and what the ledger says, compared with
//! each other: the endpoint counts POSTs, the pool counts requests, and the terminal's usage
//! rows count what the turn itself booked. A double that agreed with itself would pass a
//! ledger-only test, so the endpoint is a real loopback socket.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, OnceLock};

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;

use pet_harness::tasks::{SpawnRequest, TaskBudget, WorkspaceMode};
use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::ports::{
    BoxFut, DispatchAccounting, ModelLimits, Provider, ProviderError, ProviderErrorClass,
    ProviderOutcome, ProviderRequest, ProviderSink,
};
use pet_kernel::{CancelToken, Identity};
use pet_loop::{NullDisplay, RefusingBroker, SharedSteering, TurnControl};
use pet_permission::PolicyConfig;
use pet_providers::openai::{OpenAiCompatConfig, OpenAiCompatProvider};
use pet_rpc::server::Backend;

// ---------------------------------------------------------------------------
// the loopback endpoint
// ---------------------------------------------------------------------------

type Handler = Arc<dyn Fn(&Value) -> String + Send + Sync>;

struct Endpoint {
    base_url: String,
    seen: Arc<AtomicUsize>,
}

impl Endpoint {
    async fn start(handler: Handler) -> Endpoint {
        let listener = TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("local address");
        let seen = Arc::new(AtomicUsize::new(0));
        let counter = Arc::clone(&seen);
        tokio::spawn(async move {
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                counter.fetch_add(1, Ordering::SeqCst);
                let handler = Arc::clone(&handler);
                tokio::spawn(async move {
                    let Some((stream, raw)) = read_request(stream).await else {
                        return;
                    };
                    let body: Value = serde_json::from_str(&raw).unwrap_or(Value::Null);
                    let reply = tokio::task::block_in_place(|| handler(&body));
                    respond(stream, &reply).await;
                });
            }
        });
        Endpoint {
            base_url: format!("http://{address}"),
            seen,
        }
    }

    fn requests(&self) -> usize {
        self.seen.load(Ordering::SeqCst)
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

fn tool_call_body(wire_name: &str, arguments: &Value) -> String {
    let call = json!({
        "id": "chatcmpl-call",
        "object": "chat.completion.chunk",
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "tool_calls": [{
                "index": 0,
                "id": "call_boundary",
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

fn redirect_reply() -> String {
    "HTTP/1.1 307 Redirect\r\nLocation: /moved\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        .to_string()
}

async fn read_request(
    mut stream: tokio::net::TcpStream,
) -> Option<(tokio::net::TcpStream, String)> {
    let mut buffer = Vec::new();
    let mut chunk = [0u8; 4096];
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
            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        )
    };
    let _ = stream.write_all(response.as_bytes()).await;
    let _ = stream.flush().await;
    let _ = stream.shutdown().await;
}

fn offered(body: &Value) -> Vec<String> {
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
    let names = offered(body);
    names
        .iter()
        .find(|name| name.contains(needle))
        .unwrap_or_else(|| panic!("no tool named *{needle}* is offered: {names:?}"))
        .clone()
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
        "pet-accounting-{label}-{}-{}",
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

fn budget_row(harness: &Harness, turn: &str) -> Value {
    harness
        .store()
        .audit_log(500)
        .expect("audit log")
        .into_iter()
        .find(|row| row.kind == "task_budget" && row.detail["turnId"] == turn)
        .map(|row| row.detail)
        .unwrap_or_else(|| panic!("no task_budget row for {turn}"))
}

/// Blocks until the child of `turn` has written its result row, so the parent's
/// answer request always sees the result the way T2 folds it.
fn wait_for_child_result(slot: &OnceLock<pet_store::Store>, turn: &str) {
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

async fn wait_for_budget_row(harness: &Harness, turn: &str) -> Value {
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(30);
    while std::time::Instant::now() < deadline {
        if let Some(row) = harness
            .store()
            .audit_log(500)
            .expect("audit log")
            .into_iter()
            .find(|row| row.kind == "task_budget" && row.detail["turnId"] == turn)
        {
            return row.detail;
        }
        tokio::time::sleep(std::time::Duration::from_millis(20)).await;
    }
    panic!("no task_budget row for {turn}");
}

async fn wait_until(mut condition: impl FnMut() -> bool, label: &str) {
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(20);
    while std::time::Instant::now() < deadline {
        if condition() {
            return;
        }
        tokio::time::sleep(std::time::Duration::from_millis(5)).await;
    }
    panic!("timed out waiting for {label}");
}

/// A request the model would have to answer with the parent's table attached. A child turn
/// has no parent scheduling `task.*` tool in its table (only `task.respond`), so this is the
/// difference between the two callers of one harness provider without a second provider
/// instance.
fn is_child_request(request: &ProviderRequest) -> bool {
    !request.tools.is_empty()
        && !request
            .tools
            .iter()
            .any(|tool| tool.name.starts_with("task.") && tool.name != "task.respond")
}

#[derive(Clone, Copy, PartialEq)]
enum ChildMode {
    /// The child's one dispatch is authorized by the adapter's own call point, then the
    /// future never finishes: the child's hard deadline is the only thing that can end it.
    HangAfterAuthorize,
    /// The future never finishes before the adapter's authorization: nothing is charged and
    /// nothing is sent, and only the turn's own end can close it.
    HangBeforeAuthorize,
    /// The child was really called and the call answers `RequestRejected` with no wire stage.
    RejectAfterCall,
    /// The child's future waits for its own token and then refuses before the adapter.
    StopBeforeAdapter,
}

struct ChildDoubles {
    inner: Arc<OpenAiCompatProvider>,
    mode: ChildMode,
    child_calls: Arc<AtomicUsize>,
    dispatching: Arc<AtomicUsize>,
    stop_park: Arc<AtomicBool>,
    stop_release: Arc<AtomicBool>,
    accounting: DispatchAccounting,
}

impl Provider for ChildDoubles {
    fn provider_id(&self) -> &str {
        self.inner.provider_id()
    }

    fn default_model_id(&self) -> &str {
        self.inner.default_model_id()
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        self.inner.model_limits()
    }

    fn model_capabilities(&self) -> Option<pet_kernel::ports::ModelCapabilities> {
        self.inner.model_capabilities()
    }

    fn dispatch_accounting(&self) -> DispatchAccounting {
        self.dispatching.fetch_add(1, Ordering::SeqCst);
        if self.stop_park.load(Ordering::SeqCst) {
            // Parked after the loop's own Stop checks and before the budget wrapper's
            // authorization: the token can be cancelled in this window, and nothing has
            // been charged or sent.
            let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
            while !self.stop_release.load(Ordering::SeqCst) && std::time::Instant::now() < deadline
            {
                std::thread::sleep(std::time::Duration::from_millis(2));
            }
        }
        self.accounting
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            if !is_child_request(&request) {
                return self.inner.stream(request, sink, cancel).await;
            }
            self.child_calls.fetch_add(1, Ordering::SeqCst);
            match self.mode {
                ChildMode::HangAfterAuthorize => {
                    // The real adapters claim the dispatch immediately before their first
                    // byte; a double that skipped this step would never charge the pool.
                    if let Err(error) = pet_kernel::ports::authorize_model_dispatch() {
                        return Err(*error);
                    }
                    std::future::pending::<()>().await;
                    unreachable!()
                }
                ChildMode::HangBeforeAuthorize => {
                    std::future::pending::<()>().await;
                    unreachable!()
                }
                ChildMode::RejectAfterCall => {
                    if let Err(error) = pet_kernel::ports::authorize_model_dispatch() {
                        return Err(*error);
                    }
                    Err(ProviderError::new(
                        ProviderErrorClass::RequestRejected,
                        "the script refused this request after it was really called",
                    ))
                }
                ChildMode::StopBeforeAdapter => {
                    cancel.cancelled().await;
                    Err(ProviderError::cancelled())
                }
            }
        })
    }
}

fn child_doubles(
    endpoint: &Endpoint,
    mode: ChildMode,
    accounting: DispatchAccounting,
) -> (Arc<ChildDoubles>, ChildHandles) {
    let child_calls = Arc::new(AtomicUsize::new(0));
    let dispatching = Arc::new(AtomicUsize::new(0));
    let stop_park = Arc::new(AtomicBool::new(false));
    let stop_release = Arc::new(AtomicBool::new(false));
    let provider = Arc::new(ChildDoubles {
        inner: endpoint.provider(),
        mode,
        child_calls: Arc::clone(&child_calls),
        dispatching: Arc::clone(&dispatching),
        stop_park: Arc::clone(&stop_park),
        stop_release: Arc::clone(&stop_release),
        accounting,
    });
    (
        provider,
        ChildHandles {
            child_calls,
            dispatching,
            stop_park,
            stop_release,
        },
    )
}

struct ChildHandles {
    child_calls: Arc<AtomicUsize>,
    dispatching: Arc<AtomicUsize>,
    stop_park: Arc<AtomicBool>,
    stop_release: Arc<AtomicBool>,
}

/// The parent's two requests: spawn a detached child, then answer.
fn delegating_handler(child_budget: Value) -> Handler {
    Arc::new(move |body: &Value| {
        if tool_results(body).is_empty() {
            tool_call_body(
                &wire_name_for(body, "spawn"),
                &json!({
                    "task": "read notes.txt",
                    "workspaceMode": "read_only",
                    "detach": true,
                    "budget": child_budget,
                }),
            )
        } else {
            final_text_body("delegated")
        }
    })
}

fn child_usage_rows(harness: &Harness, turn: &str, task_id: &str) -> (Vec<Value>, String) {
    use pet_harness::tasks::model::namespaced_child_id;
    let session = namespaced_child_id("session", &identity(turn).session_id, task_id);
    let branch = namespaced_child_id("branch", &session, task_id);
    let child_turn = namespaced_child_id("turn", &session, task_id);
    let terminal = harness
        .store()
        .read_turn_terminal(&session, &branch, Some(&child_turn))
        .expect("read terminal")
        .expect("the child turn has a terminal");
    let rows = terminal.payload["usage"]["requests"]
        .as_array()
        .cloned()
        .unwrap_or_default();
    (rows, child_turn)
}

// ---------------------------------------------------------------------------
// ① a Stop that lands before dispatch: neither the pool nor the wire hears about it
// ---------------------------------------------------------------------------

/// The shared gate both the parent's and the child's budget wrapper use: a token already
/// cancelled at entry cannot authorize a dispatch, in either accounting mode. This is the
/// unit the two harness wrappers delegate to, so it is stated once here.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_stop_that_landed_before_dispatch_never_authorizes_or_sends() {
    for accounting in [
        DispatchAccounting::SingleInvocation,
        DispatchAccounting::PerDispatch,
    ] {
        let cancel = CancelToken::new();
        assert!(cancel.cancel("user_stop", "2026-01-01T00:00:00Z"));
        let authorized = Arc::new(AtomicUsize::new(0));
        let dispatched = Arc::new(AtomicUsize::new(0));
        let authorized_by_closure = Arc::clone(&authorized);
        let dispatched_by_closure = Arc::clone(&dispatched);
        let result = pet_kernel::ports::with_model_dispatch_authority(
            accounting,
            cancel.clone(),
            4,
            move || {
                authorized_by_closure.fetch_add(1, Ordering::SeqCst);
                Ok(())
            },
            move || {
                dispatched_by_closure.fetch_add(1, Ordering::SeqCst);
                Box::pin(async { Ok::<(), ProviderError>(()) })
            },
        )
        .await;
        assert!(
            result.is_err(),
            "{accounting:?}: a stopped call is not a request"
        );
        assert_eq!(
            authorized.load(Ordering::SeqCst),
            0,
            "{accounting:?}: nothing was charged"
        );
        assert_eq!(
            dispatched.load(Ordering::SeqCst),
            0,
            "{accounting:?}: nothing was sent"
        );
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_parent_stop_before_the_adapter_sends_and_books_nothing() {
    let endpoint = Endpoint::start(Arc::new(|_| final_text_body("never"))).await;
    let (provider, handles) = child_doubles(
        &endpoint,
        ChildMode::HangAfterAuthorize,
        DispatchAccounting::PerDispatch,
    );
    handles.stop_park.store(true, Ordering::SeqCst);
    let root = temp_root("parent-stop");
    let harness = Harness::open(config(&root, 4))
        .unwrap()
        .with_provider(provider);
    let turn = "turn:parent-stop";
    let control = control();
    let cancel = control.cancel.clone();
    let parent = harness.clone();
    let run = tokio::spawn(async move {
        parent
            .run_once(
                identity(turn),
                "submission:parent-stop",
                &json!({"text": "hello"}),
                control,
            )
            .await
            .unwrap()
    });
    wait_until(
        || handles.dispatching.load(Ordering::SeqCst) >= 1,
        "the parent to reach its first dispatch",
    )
    .await;
    cancel.cancel("user_stop", "2026-01-01T00:00:00Z");
    handles.stop_release.store(true, Ordering::SeqCst);
    let report = run.await.unwrap();
    assert_eq!(
        report.terminal_state,
        pet_kernel::event::TerminalState::Cancelled
    );
    assert_eq!(endpoint.requests(), 0, "no POST reached the endpoint");
    assert!(
        report.request_usage.is_empty(),
        "{:?}",
        report.request_usage
    );
    assert_eq!(report.model_calls, 0);
    assert_eq!(budget_row(&harness, turn)["parentSpent"], 0);
    drop(harness);
    let _ = std::fs::remove_dir_all(root);
}

// ---------------------------------------------------------------------------
// ② SingleInvocation: one real call is one row, even when the call is cut
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_legacy_child_call_cut_by_the_hard_deadline_books_one_row() {
    let root = temp_root("legacy-deadline");
    let endpoint = Endpoint::start(delegating_handler(json!({
        "modelRequests": 3,
        "wallClockMs": 900,
    })))
    .await;
    let (provider, handles) = child_doubles(
        &endpoint,
        ChildMode::HangAfterAuthorize,
        DispatchAccounting::SingleInvocation,
    );
    let harness = Harness::open(config(&root, 6))
        .unwrap()
        .with_workflow(ApprovalPolicy::Allow)
        .with_provider(provider);
    enable_detached_children(&harness);
    let turn = "turn:legacy-deadline";
    let report = harness
        .run_once(
            identity(turn),
            "submission:legacy-deadline",
            &json!({"text": "delegate"}),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(report.model_calls, 2, "{report:?}");
    assert_eq!(report.request_usage.len(), 2, "{report:?}");
    let budget = wait_for_budget_row(&harness, turn).await;
    assert_eq!(budget["parentSpent"], 2);
    let (task_id, spent) = budget["spentByChild"]
        .as_object()
        .unwrap()
        .iter()
        .next()
        .expect("the child's one call is charged");
    assert_eq!(spent, &json!(1), "one real legacy invocation is one charge");
    assert!(handles.child_calls.load(Ordering::SeqCst) == 1);
    let (rows, _) = child_usage_rows(&harness, turn, task_id);
    assert_eq!(rows.len(), 1, "one real call is one usage row: {rows:?}");
    let row = &rows[0];
    assert_eq!(row["requestKind"], "planner");
    let charged = row["reserved"]["inputTokens"]
        .as_u64()
        .or_else(|| row["estimated"]["inputTokens"].as_u64())
        .unwrap_or(0);
    assert!(
        charged > 0,
        "the original prompt is charged, not zero: {row}"
    );
    assert!(
        !row["contextComposition"].is_null(),
        "the row keeps the composition the request was composed with: {row}"
    );
    assert_eq!(endpoint.requests(), 2, "the child never reached the wire");
    drop(harness);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_real_call_that_answers_request_rejected_still_books_one_row() {
    let root = temp_root("legacy-rejected");
    let turn = "turn:legacy-rejected";
    let store_slot: Arc<OnceLock<pet_store::Store>> = Arc::new(OnceLock::new());
    let handler_slot = Arc::clone(&store_slot);
    let endpoint = Endpoint::start(Arc::new(move |body: &Value| {
        if tool_results(body).is_empty() {
            tool_call_body(
                &wire_name_for(body, "spawn"),
                &json!({
                    "task": "read notes.txt",
                    "workspaceMode": "read_only",
                    "detach": true,
                    "budget": {"modelRequests": 3},
                }),
            )
        } else {
            wait_for_child_result(&handler_slot, turn);
            final_text_body("delegated")
        }
    }))
    .await;
    let (provider, handles) = child_doubles(
        &endpoint,
        ChildMode::RejectAfterCall,
        DispatchAccounting::SingleInvocation,
    );
    let harness = Harness::open(config(&root, 6))
        .unwrap()
        .with_workflow(ApprovalPolicy::Allow)
        .with_provider(provider);
    enable_detached_children(&harness);
    store_slot
        .set(harness.store().clone())
        .expect("the store slot is set once");
    let report = harness
        .run_once(
            identity(turn),
            "submission:legacy-rejected",
            &json!({"text": "delegate"}),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(
        report.model_calls, 3,
        "the spawn, the answer, and the answer that folded the child's result: {report:?}"
    );
    assert_eq!(handles.child_calls.load(Ordering::SeqCst), 1);
    let budget = wait_for_budget_row(&harness, turn).await;
    let (task_id, spent) = budget["spentByChild"]
        .as_object()
        .unwrap()
        .iter()
        .next()
        .expect("the real call is charged");
    assert_eq!(spent, &json!(1));
    let (rows, _) = child_usage_rows(&harness, turn, task_id);
    assert_eq!(
        rows.len(),
        1,
        "a called provider's refusal is not a pre-dispatch refusal: {rows:?}"
    );
    assert!(
        !rows[0]["missing"].is_null(),
        "the row records that the provider reported no usage: {}",
        rows[0]
    );
    assert_eq!(
        endpoint.requests(),
        3,
        "the parent's three POSTs; the child never reached the wire"
    );
    drop(harness);
    let _ = std::fs::remove_dir_all(root);
}

// ---------------------------------------------------------------------------
// ③ a real child stop before the adapter: zero POST, zero rows, zero calls
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_child_stop_before_the_adapter_sends_and_books_nothing() {
    let root = temp_root("child-stop");
    let turn = "turn:child-stop";
    let store_slot: Arc<OnceLock<pet_store::Store>> = Arc::new(OnceLock::new());
    let handler_slot = Arc::clone(&store_slot);
    let endpoint = Endpoint::start(Arc::new(move |body: &Value| {
        if tool_results(body).is_empty() {
            tool_call_body(
                &wire_name_for(body, "spawn"),
                &json!({
                    "task": "read notes.txt",
                    "workspaceMode": "read_only",
                    "detach": true,
                    "budget": {"modelRequests": 3},
                }),
            )
        } else {
            wait_for_child_result(&handler_slot, turn);
            final_text_body("delegated")
        }
    }))
    .await;
    let (provider, handles) = child_doubles(
        &endpoint,
        ChildMode::StopBeforeAdapter,
        DispatchAccounting::PerDispatch,
    );
    let harness = Harness::open(config(&root, 6))
        .unwrap()
        .with_workflow(ApprovalPolicy::Allow)
        .with_provider(provider);
    enable_detached_children(&harness);
    store_slot
        .set(harness.store().clone())
        .expect("the store slot is set once");
    let identity = identity(turn);
    let parent = harness.clone();
    let run = tokio::spawn(async move {
        parent
            .run_once(
                identity.clone(),
                "submission:child-stop",
                &json!({"text": "delegate"}),
                control(),
            )
            .await
            .unwrap()
    });
    wait_until(
        || handles.child_calls.load(Ordering::SeqCst) >= 1,
        "the child to enter its provider",
    )
    .await;
    let tasks = harness.tasks();
    let task_id = tasks
        .list(turn)
        .first()
        .expect("the child row")
        .task_id
        .clone();
    tasks
        .cancel_child(turn, "session:f0-task1", &task_id, "user_stop_child")
        .await
        .expect("the child stops");
    let report = run.await.unwrap();
    assert_eq!(
        report.model_calls, 3,
        "the spawn, the answer, and the answer that folded the cancelled child's result: {report:?}"
    );
    let budget = wait_for_budget_row(&harness, turn).await;
    assert_eq!(budget["parentSpent"], 3);
    assert!(
        budget["spentByChild"].as_object().unwrap().is_empty(),
        "the stop landed before the child's adapter authorized anything: {budget}"
    );
    let (rows, _) = child_usage_rows(&harness, turn, &task_id);
    assert!(
        rows.is_empty(),
        "a call that never reached the adapter books no row: {rows:?}"
    );
    assert_eq!(endpoint.requests(), 3, "only the parent's three POSTs");
    drop(harness);
    let _ = std::fs::remove_dir_all(root);
}

// ---------------------------------------------------------------------------
// ④ the hard deadline with no frame: one terminal, nothing spent on the wire
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_child_deadline_before_the_first_frame_settles_the_started_turn_once() {
    let root = temp_root("child-deadline-no-frame");
    let endpoint = Endpoint::start(delegating_handler(json!({
        "modelRequests": 3,
        "wallClockMs": 700,
    })))
    .await;
    let (provider, handles) = child_doubles(
        &endpoint,
        ChildMode::HangBeforeAuthorize,
        DispatchAccounting::PerDispatch,
    );
    let harness = Harness::open(config(&root, 6))
        .unwrap()
        .with_workflow(ApprovalPolicy::Allow)
        .with_provider(provider);
    enable_detached_children(&harness);
    let turn = "turn:child-deadline-no-frame";
    let parent = harness.clone();
    let run = tokio::spawn(async move {
        parent
            .run_once(
                identity(turn),
                "submission:child-deadline-no-frame",
                &json!({"text": "delegate"}),
                control(),
            )
            .await
            .unwrap()
    });
    let task_id = {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
        loop {
            if let Some(child) = harness.tasks().list(turn).first() {
                break child.task_id.clone();
            }
            assert!(
                std::time::Instant::now() < deadline,
                "the child row never appeared"
            );
            tokio::time::sleep(std::time::Duration::from_millis(5)).await;
        }
    };
    let report = run.await.unwrap();
    assert_eq!(report.model_calls, 2, "{report:?}");
    assert_eq!(handles.child_calls.load(Ordering::SeqCst), 1);
    let budget = wait_for_budget_row(&harness, turn).await;
    assert_eq!(budget["parentSpent"], 2);
    assert!(
        budget["spentByChild"].as_object().unwrap().is_empty(),
        "no dispatch was authorized before the deadline: {budget}"
    );
    let (rows, child_turn) = child_usage_rows(&harness, turn, &task_id);
    assert!(rows.is_empty(), "no frame means no model row: {rows:?}");
    use pet_harness::tasks::model::namespaced_child_id;
    let session = namespaced_child_id("session", &identity(turn).session_id, &task_id);
    let branch = namespaced_child_id("branch", &session, &task_id);
    let terminals: Vec<_> = harness
        .store()
        .read_all_events(&session, &branch)
        .unwrap()
        .into_iter()
        .filter(|event| event.category == pet_kernel::event::Category::TurnTerminal)
        .collect();
    assert_eq!(terminals.len(), 1, "exactly one deadline terminal");
    assert!(terminals[0].payload["reasonCodes"]
        .to_string()
        .contains("budget_wall_clock"));
    let projection = harness.store().turn(&child_turn).unwrap().unwrap();
    assert_eq!(
        projection.terminal_state.as_deref(),
        Some("budget_exhausted")
    );
    let terminal = &terminals[0].payload;
    assert_eq!(terminal["terminalState"], "budget_exhausted");
    let digest = terminal["budgetSnapshotRef"]["digest"].as_str().unwrap();
    let snapshot: Value =
        serde_json::from_slice(&harness.store().get_blob(digest).unwrap()).unwrap();
    let schema: Value = serde_json::from_str(include_str!(
        "../../../contracts/turn-lifecycle.schema.json"
    ))
    .unwrap();
    jsonschema::validator_for(&schema)
        .unwrap()
        .validate(&snapshot)
        .unwrap();
    let trigger = &snapshot["budgetMeasurement"]["trigger"];
    assert_eq!(trigger["code"], "budget_wall_clock");
    // The requested 700 ms is below the service's effective minimum.
    let limit = pet_harness::tasks::model::MIN_CHILD_WALL_CLOCK_MS;
    assert_eq!(trigger["limit"], limit);
    assert_eq!(trigger["dimension"], "wall_clock");
    assert!(trigger["observed"].as_u64().unwrap() >= limit);
    assert_eq!(snapshot["turnId"], child_turn);
    assert_eq!(snapshot["recordKind"], "budget_snapshot");
    let measured = &snapshot["budgetMeasurement"]["measured"];
    assert_eq!(measured["wallClock"]["budgetMs"], trigger["limit"]);
    assert_eq!(measured["wallClock"]["usedMs"], trigger["observed"]);
    assert_eq!(measured["modelRequests"]["used"], 0);
    assert_eq!(
        endpoint.requests(),
        2,
        "the child's first POST never left the process"
    );
    drop(harness);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_deadline_that_fires_before_a_turn_started_fabricates_no_turn() {
    // The control: a child whose runner never records a turn start. The service's hard
    // deadline still settles the task, but no turn is invented for work that never began.
    use pet_harness::tasks::{
        ChildRunContext, ChildRunOutcome, ChildRunner, ParentScope, TaskConfig, TaskService,
    };
    struct Waiting;
    impl ChildRunner for Waiting {
        fn run(&self, _ctx: ChildRunContext, cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
            Box::pin(async move {
                cancel.cancelled().await;
                ChildRunOutcome::cancelled("stopped before it started")
            })
        }
    }
    let root = temp_root("no-start-control");
    let store = pet_store::Store::open(pet_store::StoreOptions::new(
        root.join("store"),
        "profile:f0-task1",
        "instance:f0-task1",
        1,
    ))
    .expect("store");
    let service = TaskService::new(TaskConfig::new(2), Arc::new(Waiting), root.join("tasks"))
        .with_store(store.clone());
    let workspace = root.join("workspace");
    let scope = ParentScope::turn("turn:no-start", "session:parent", &workspace, 4);
    let request = SpawnRequest {
        task: "wait".to_string(),
        workspace_mode: WorkspaceMode::ReadOnly,
        allowed_paths: Vec::new(),
        budget: TaskBudget::requests(2),
        deadline_ms: Some(400),
        role_id: None,
        detach: false,
        origin: Default::default(),
    };
    let receipt = service.spawn(&scope, request).await.expect("spawned");
    wait_until(
        || {
            service
                .child(&receipt.task_id)
                .map(|child| child.phase.is_terminal())
                .unwrap_or(false)
        },
        "the deadline to settle the child",
    )
    .await;
    use pet_harness::tasks::model::namespaced_child_id;
    let session = namespaced_child_id("session", "session:parent", &receipt.task_id);
    let branch = namespaced_child_id("branch", &session, &receipt.task_id);
    let turn = namespaced_child_id("turn", &session, &receipt.task_id);
    assert!(
        store.turn(&turn).unwrap().is_none(),
        "a runner that never started a turn must not leave one behind"
    );
    assert!(store
        .read_turn_terminal(&session, &branch, Some(&turn))
        .unwrap()
        .is_none());
    drop(service);
    let _ = std::fs::remove_dir_all(root);
}

// ---------------------------------------------------------------------------
// ⑤ a real goal continuation: one logical unit, two requests on the turn's pool
// ---------------------------------------------------------------------------

fn manual_goal(
    id: &str,
    workspace_id: &str,
    max_work_requests: u64,
) -> pet_harness::goals::GoalRecord {
    use pet_harness::goals::{AcceptanceSpec, GoalBudget, GoalRecord};
    let acceptance: AcceptanceSpec = serde_json::from_value(json!({
        "mode": "all",
        "criteria": [{
            "id": "criterion:one",
            "statement": "approve",
            "kind": "manual",
            "required": true,
            "evidence": {},
            "independence": "user_attested"
        }]
    }))
    .unwrap();
    GoalRecord::create(
        id,
        "test goal",
        workspace_id,
        "config:test",
        acceptance,
        GoalBudget {
            max_work_requests: Some(max_work_requests),
            ..GoalBudget::default()
        },
        true,
    )
    .unwrap()
}

fn save_goal(harness: &Harness, goal: pet_harness::goals::GoalRecord) {
    use pet_harness::goals::GoalService;
    let mutation = format!("mutation:create:{}", goal.goal_id);
    GoalService::new(harness.store().clone())
        .save(goal, None, &mutation)
        .unwrap();
}

async fn wait_for_turn_terminal(
    harness: &Harness,
    session: &str,
    branch: &str,
    turn: &str,
) -> pet_kernel::event::EventEnvelope {
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(20);
    while std::time::Instant::now() < deadline {
        if let Some(terminal) = harness
            .store()
            .read_turn_terminal(session, branch, Some(turn))
            .expect("read terminal")
        {
            return terminal;
        }
        tokio::time::sleep(std::time::Duration::from_millis(10)).await;
    }
    panic!("no terminal for {turn}");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_session_goal_continuation_charges_one_goal_unit_and_two_turn_requests() {
    let sequence = AtomicUsize::new(0);
    let endpoint = Endpoint::start(Arc::new(move |_| {
        if sequence.fetch_add(1, Ordering::SeqCst) == 0 {
            redirect_reply()
        } else {
            final_text_body("continued")
        }
    }))
    .await;
    let counting = Arc::new(AtomicUsize::new(0));
    struct Counting {
        inner: Arc<OpenAiCompatProvider>,
        calls: Arc<AtomicUsize>,
    }
    impl Provider for Counting {
        fn provider_id(&self) -> &str {
            self.inner.provider_id()
        }
        fn default_model_id(&self) -> &str {
            self.inner.default_model_id()
        }
        fn model_limits(&self) -> Option<ModelLimits> {
            self.inner.model_limits()
        }
        fn dispatch_accounting(&self) -> DispatchAccounting {
            self.inner.dispatch_accounting()
        }
        fn stream<'a>(
            &'a self,
            request: ProviderRequest,
            sink: &'a mut dyn ProviderSink,
            cancel: CancelToken,
        ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
            self.calls.fetch_add(1, Ordering::SeqCst);
            self.inner.stream(request, sink, cancel)
        }
    }
    let root = temp_root("goal-session");
    let mut config = config(&root, 6);
    config.workspace_id = "workspace:goal-session".to_string();
    let harness = Harness::open(config)
        .unwrap()
        .with_provider(Arc::new(Counting {
            inner: endpoint.provider(),
            calls: Arc::clone(&counting),
        }));
    save_goal(
        &harness,
        manual_goal("goal:session", "workspace:goal-session", 1),
    );
    let identity = Identity::new(
        "profile:f0-task1",
        "instance:f0-task1",
        1,
        "backend:local-harness",
        "session:goal-session",
        "branch:main",
    );
    let submission = "submission:goal-session";
    let payload = json!({
        "text": "continue the goal",
        "goalContinuation": {"goalId": "goal:session", "expectedRevision": 1},
    });
    let receipt = harness
        .accept(&identity, submission, &payload, None)
        .expect("accepted");
    let receipt = harness
        .start_turn_receipt(&identity, receipt.receipt().clone(), submission, &payload)
        .expect("started");
    let turn = receipt.turn_id.expect("the turn that took the submission");
    let terminal =
        wait_for_turn_terminal(&harness, &identity.session_id, &identity.branch_id, &turn).await;
    let rows = terminal.payload["usage"]["requests"]
        .as_array()
        .cloned()
        .unwrap_or_default();
    assert_eq!(rows.len(), 2, "307 then 200 are two rows: {rows:?}");
    assert_eq!(endpoint.requests(), 2);
    let budget = wait_for_budget_row(&harness, &turn).await;
    assert_eq!(
        budget["parentSpent"], 2,
        "both requests are the current turn's: {budget}"
    );
    let (_, goal) = pet_harness::goals::GoalService::new(harness.store().clone())
        .read("goal:session")
        .unwrap()
        .unwrap();
    assert_eq!(goal.budget_spent.work_requests, 1, "one goal unit, not two");
    assert_eq!(goal.last_turn_id.as_deref(), Some(turn.as_str()));

    save_goal(
        &harness,
        manual_goal("goal:refused", "workspace:goal-session", 1),
    );
    let service = pet_harness::goals::GoalService::new(harness.store().clone());
    let (revision, mut refused_goal) = service
        .read("goal:refused")
        .expect("read the goal")
        .expect("the goal exists");
    refused_goal.budget_spent.work_requests = 1;
    refused_goal.revision = revision + 1;
    service
        .save(refused_goal, Some(revision), "mutation:exhaust")
        .expect("the exhausted record is saved");
    let refused_revision = revision + 1;
    let submission = "submission:goal-refused";
    let payload = json!({
        "text": "continue the refused goal",
        "goalContinuation": {"goalId": "goal:refused", "expectedRevision": refused_revision},
    });
    let before = counting.load(Ordering::SeqCst);
    let receipt = harness
        .accept(&identity, submission, &payload, None)
        .expect("accepted");
    let refused =
        harness.start_turn_receipt(&identity, receipt.receipt().clone(), submission, &payload);
    let refusal = refused.expect_err("an exhausted goal does not start a turn");
    assert_eq!(refusal.code, pet_rpc::RpcCode::InvalidParams);
    assert!(
        refusal.message.contains("budget exceeded") && refusal.message.contains("resume"),
        "the refusal names the exhausted budget and the way out: {refusal:?}"
    );
    assert_eq!(
        counting.load(Ordering::SeqCst),
        before,
        "the provider was never entered"
    );
    assert_eq!(endpoint.requests(), 2);
    let (_, refused) = pet_harness::goals::GoalService::new(harness.store().clone())
        .read("goal:refused")
        .unwrap()
        .unwrap();
    assert_eq!(
        refused.budget_spent.work_requests, 1,
        "the gate did not spend a unit"
    );
    assert!(
        refused.last_turn_id.is_none(),
        "no turn was created for the refusal"
    );
    drop(harness);
    let _ = std::fs::remove_dir_all(root);
}

// ---------------------------------------------------------------------------
// ⑥ a 503 header whose backoff does not fit: no retry POST, one charge for the one call
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_503_header_whose_backoff_cannot_fit_the_deadline_sends_no_retry() {
    let endpoint = Endpoint::start(Arc::new(|_| {
        "HTTP/1.1 503 Unavailable\r\nRetry-After: 2\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            .to_string()
    }))
    .await;
    let root = temp_root("backoff-deadline");
    let mut config = config(&root, 4);
    config.loop_config.budget.max_wall_clock_ms = 120_000;
    config.loop_config.wall_clock_explicit = true;
    config.loop_config.request_timeout_ms = 300;
    let harness = Harness::open(config)
        .unwrap()
        .with_provider(endpoint.provider());
    let turn = "turn:backoff-deadline";
    let report = harness
        .run_once(
            identity(turn),
            "submission:backoff-deadline",
            &json!({"text": "hello"}),
            control(),
        )
        .await
        .unwrap();
    assert_eq!(
        endpoint.requests(),
        1,
        "the 503's backoff did not fit, so the request was not repeated"
    );
    assert_eq!(report.model_calls, 1);
    assert_eq!(report.request_usage.len(), 1);
    let first = &report.request_usage[0];
    assert_eq!(first.attempt, 1);
    assert!(first.reserved.is_some(), "the one POST is reserved");
    assert_eq!(budget_row(&harness, turn)["parentSpent"], 1);
    assert!(
        !report
            .reason_codes
            .iter()
            .any(|code| code.code == "budget_wall_clock"),
        "the ceiling here is the request cap, not the wall clock: {:?}",
        report.reason_codes
    );
    drop(harness);
    let _ = std::fs::remove_dir_all(root);
}

// ---------------------------------------------------------------------------
// 7. a lock held through every bounded attempt: pending kept, nothing published
// ---------------------------------------------------------------------------

/// The settlement's own retry is bounded, and a lock that outlives it must leave the
/// decided record pending with its reason — not publish a success the store never wrote,
/// and not restart or re-send the child. Releasing the lock then lets the existing retry
/// write that same record exactly once.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_store_lock_that_outlives_the_bounded_attempts_keeps_the_settlement_pending() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let (child_post, posted) = tokio::sync::oneshot::channel();
    let posts = Arc::new(AtomicUsize::new(0));
    let counted = Arc::clone(&posts);
    let server = tokio::spawn(async move {
        let mut child_post = Some(child_post);
        let mut requests = 0;
        let mut hanging = None;
        loop {
            let (stream, _) = listener.accept().await.unwrap();
            let (stream, raw) = read_request(stream).await.unwrap();
            let body: Value = serde_json::from_str(&raw).unwrap();
            counted.fetch_add(1, Ordering::SeqCst);
            if !offered(&body)
                .iter()
                .any(|name| name.contains("task") && !name.contains("respond"))
            {
                requests += 1;
                if requests == 1 {
                    respond(stream, &redirect_reply()).await;
                } else {
                    let mut stream = stream;
                    let body = sse(&json!({
                        "choices": [],
                        "usage": {"prompt_tokens": 25, "completion_tokens": 9, "total_tokens": 34}
                    }));
                    let head = format!(
                        "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\n\r\n",
                        body.len() + 100
                    );
                    stream.write_all(head.as_bytes()).await.unwrap();
                    stream.write_all(body.as_bytes()).await.unwrap();
                    assert!(hanging.replace(stream).is_none());
                    child_post.take().unwrap().send(()).unwrap();
                }
            } else if tool_results(&body).is_empty() {
                respond(
                    stream,
                    &tool_call_body(
                        &wire_name_for(&body, "spawn"),
                        &json!({
                            "task": "read notes.txt",
                            "workspaceMode": "read_only",
                            "detach": true,
                            "budget": {"modelRequests": 2, "wallClockMs": 30000},
                        }),
                    ),
                )
                .await;
            } else {
                respond(stream, &final_text_body("delegated")).await;
            }
        }
    });
    let root = temp_root("busy-settlement");
    let config = config(&root, 6);
    let provider = OpenAiCompatProvider::with_key(
        OpenAiCompatConfig::new(
            &format!("http://{addr}"),
            "loopback-model",
            ModelLimits {
                context_window: 131_072,
                max_output_tokens: 8_192,
            },
        ),
        "sk-test-not-a-real-key",
    )
    .unwrap();
    let harness = Harness::open(config)
        .unwrap()
        .with_workflow(ApprovalPolicy::Allow)
        .with_provider(Arc::new(provider));
    enable_detached_children(&harness);
    let turn = "turn:busy-settlement";
    let parent = harness.clone();
    let run = tokio::spawn(async move {
        parent
            .run_once(
                identity(turn),
                "submission:busy-settlement",
                &json!({"text": "delegate"}),
                control(),
            )
            .await
            .unwrap()
    });
    tokio::time::timeout(std::time::Duration::from_secs(8), posted)
        .await
        .expect("the child reached B")
        .unwrap();
    run.await.unwrap();
    let tasks = harness.tasks();
    let task_id = tasks
        .list(turn)
        .first()
        .expect("the child row")
        .task_id
        .clone();
    let db = rusqlite::Connection::open(harness.store().root().join("harness.sqlite3")).unwrap();
    db.execute_batch("BEGIN IMMEDIATE").unwrap();
    tokio::time::timeout(std::time::Duration::from_secs(120), async {
        while tasks.settlement_failure(&task_id).is_none() {
            tokio::time::sleep(std::time::Duration::from_millis(50)).await;
        }
    })
    .await
    .expect("the bounded attempts to give up and keep the record pending");
    let failure = tasks
        .settlement_failure(&task_id)
        .expect("the reason is kept");
    assert!(
        failure.to_lowercase().contains("lock") || failure.to_lowercase().contains("busy"),
        "the reason names the lock: {failure}"
    );
    assert!(
        !tasks.list(turn)[0].phase.is_terminal(),
        "the child is not settled while the record is pending"
    );
    use pet_harness::tasks::model::namespaced_child_id;
    let session = namespaced_child_id("session", &identity(turn).session_id, &task_id);
    let branch = namespaced_child_id("branch", &session, &task_id);
    let child_turn = namespaced_child_id("turn", &session, &task_id);
    assert!(
        harness
            .store()
            .read_turn_terminal(&session, &branch, Some(&child_turn))
            .unwrap()
            .is_none(),
        "no durable terminal was published from a write that failed"
    );
    assert_eq!(
        harness.store().task_results(turn).unwrap().len(),
        0,
        "no task result was published either"
    );
    assert_eq!(
        posts.load(Ordering::SeqCst),
        4,
        "the child was not restarted or re-sent: the parent's two requests and the child's two"
    );
    db.execute_batch("ROLLBACK").unwrap();
    assert_eq!(
        tasks.retry_pending_settlements(turn),
        1,
        "the existing retry publishes the record it kept"
    );
    assert_eq!(
        tasks.retry_pending_settlements(turn),
        0,
        "nothing is published twice"
    );
    let terminal = harness
        .store()
        .read_turn_terminal(&session, &branch, Some(&child_turn))
        .unwrap()
        .expect("the retry wrote the terminal");
    let rows = terminal.payload["usage"]["requests"].as_array().unwrap();
    assert_eq!(rows.len(), 2, "the kept snapshot has both frames: {rows:?}");
    let budget = wait_for_budget_row(&harness, turn).await;
    let (charged_task, spent) = budget["spentByChild"]
        .as_object()
        .unwrap()
        .iter()
        .next()
        .expect("the child's two requests are charged");
    assert_eq!(charged_task, &task_id);
    assert_eq!(spent, &json!(2));
    assert_eq!(
        harness.store().task_results(turn).unwrap().len(),
        1,
        "exactly one task result after the retry"
    );
    server.abort();
    drop(harness);
    let _ = std::fs::remove_dir_all(root);
}
