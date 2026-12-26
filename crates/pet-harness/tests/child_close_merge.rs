//! The closing wait and the delivery-time merge share one budget and one state snapshot.
//!
//! These tests use the real loop, the real `TaskService`, and the real
//! `TaskSpawn -> TaskControlBridge -> TaskService` chain; only the child run itself is a
//! controllable hold, so the moment a result settles is chosen by the test instead of guessed
//! from a sleep.
//!
//! What they pin:
//!
//! * A close that ends on its idle bound is **not** followed by a second delivery-time wait:
//!   the turn delivers (with `quiescence_pending`) instead of spending another twenty seconds
//!   and then failing as inconclusive.
//! * A settled, write-capable result that no request has adopted yet is `Changed`: it is not
//!   merged under an answer that never saw it, and it stays offered for adoption. Once a
//!   request carries it, the same result becomes a `Ready` merge and lands.
//! * The prompt's four-line coordinate block never truncates the running count or the pending
//!   detail the closing wait reports.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_harness::async_inputs::AsyncInputs;
use pet_harness::background_journal::StoreBackgroundJournal;
use pet_harness::child_results::StoreChildResults;
use pet_harness::config_service::{ConfigService, LiveState, PatchReply, PatchRequest};
use pet_harness::task_messages::{ResponseRecord, TaskMessages};
use pet_harness::tasks::service::MergeReadiness;
use pet_harness::tasks::{
    ChildPlan, ChildRunContext, ChildRunOutcome, ChildRunner, ChildSpawnFacts, ParentScope,
    ResultKind, SpawnRequest, TaskBudget, TaskConfig, TaskError, TaskService, VerificationState,
    WorkspaceMode,
};
use pet_kernel::ports::{BoxFut, ChildAdoption, ChildPending, ChildResultSource, ChildTurnScope};
use pet_kernel::{CancelToken, Identity};
use pet_store::{Store, StoreOptions};
use pet_tools::background::{
    BackgroundJournal, BackgroundProcesses, ExecEndedRecord, ExecStartRecord,
};

// ---------------------------------------------------------------------------
// fixture
// ---------------------------------------------------------------------------

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-child-close-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn open_store(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root.join("store"),
        "profile:f3b",
        "instance:f3b",
        1,
    ))
    .expect("store opens")
}

fn identity_for(turn: &str) -> Identity {
    Identity::new(
        "profile:f3b",
        "instance:f3b",
        1,
        "backend:local-harness",
        "session:parent",
        "branch:main",
    )
    .with_turn(turn)
}

fn turn_scope(turn: &str) -> ChildTurnScope {
    ChildTurnScope {
        session_id: "session:parent".to_string(),
        branch_id: "branch:main".to_string(),
        turn_id: turn.to_string(),
    }
}

fn connections_document() -> Value {
    json!({
        "connections": [{
            "connectionId": "conn:main",
            "label": "主连接",
            "protocol": "openai_chat",
            "baseUrl": "http://127.0.0.1:9/v1",
            "credentialRef": "provider/main",
            "models": [{"id": "main-model", "facts": {
                "contextWindow": {"value": 131072, "source": "user"},
                "maxOutputTokens": {"value": 8192, "source": "user"},
                "toolCalling": {"state": "supported", "source": "user"}
            }}]
        }],
        "fishSchool": {"enabled": true, "roles": []},
    })
}

fn seed_connections(store: &Store, document: Value) {
    std::env::set_var(
        pet_harness::provider_factory::credential_env_name("conn:main"),
        "test-key",
    );
    let service = ConfigService::new(store.clone());
    let current = service
        .get(ConfigService::CONNECTIONS)
        .expect("read connections")
        .map(|row| row.revision);
    match service
        .patch(
            PatchRequest {
                namespace: ConfigService::CONNECTIONS.to_string(),
                expected_revision: current,
                patch: document,
                mutation_id: format!("mutation:close-{}", pet_kernel::time::now_epoch_millis()),
            },
            &LiveState::idle(),
        )
        .expect("patch runs")
    {
        PatchReply::Committed(committed) => {
            let _ = committed;
        }
        PatchReply::Conflict(_) => panic!("the seed patch conflicted"),
    }
}

/// A child that **holds** until the test releases it.
struct HeldRunner {
    started: Arc<Mutex<Vec<String>>>,
    waiting: Arc<Mutex<std::collections::HashMap<String, tokio::sync::oneshot::Sender<()>>>>,
    released: Arc<Mutex<Vec<Instant>>>,
    write: Option<String>,
}

impl HeldRunner {
    fn new() -> Arc<HeldRunner> {
        HeldRunner::with_write(None)
    }

    fn writing(path: &str) -> Arc<HeldRunner> {
        HeldRunner::with_write(Some(path.to_string()))
    }

    fn with_write(write: Option<String>) -> Arc<HeldRunner> {
        Arc::new(HeldRunner {
            started: Arc::new(Mutex::new(Vec::new())),
            waiting: Arc::new(Mutex::new(std::collections::HashMap::new())),
            released: Arc::new(Mutex::new(Vec::new())),
            write,
        })
    }

    fn started_count(&self) -> usize {
        self.started.lock().expect("started").len()
    }
    async fn release(&self, instruction: &str) {
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            if let Some(sender) = self.waiting.lock().expect("waiting").remove(instruction) {
                let _ = sender.send(());
                return;
            }
            assert!(
                Instant::now() < deadline,
                "`{instruction}` never started: {:?}",
                self.started.lock().expect("started")
            );
            tokio::time::sleep(Duration::from_millis(2)).await;
        }
    }
}

struct HeldPlan {
    started: Arc<Mutex<Vec<String>>>,
    waiting: Arc<Mutex<std::collections::HashMap<String, tokio::sync::oneshot::Sender<()>>>>,
    released: Arc<Mutex<Vec<Instant>>>,
    write: Option<String>,
}

impl ChildPlan for HeldPlan {
    fn identity(&self) -> Option<pet_harness::tasks::ChildIdentity> {
        Some(pet_harness::tasks::ChildIdentity {
            provider: "openai-compatible:conn:main".to_string(),
            model_id: "main-model".to_string(),
            connection_id: Some("conn:main".to_string()),
            protocol: Some("openai_chat".to_string()),
        })
    }

    fn into_run(
        self: Box<Self>,
        ctx: ChildRunContext,
        cancel: CancelToken,
    ) -> BoxFut<'static, ChildRunOutcome> {
        Box::pin(async move {
            let (tx, rx) = tokio::sync::oneshot::channel();
            self.started
                .lock()
                .expect("started")
                .push(ctx.instruction.clone());
            self.waiting
                .lock()
                .expect("waiting")
                .insert(ctx.instruction.clone(), tx);
            let released = tokio::select! {
                biased;
                _ = cancel.cancelled() => false,
                value = rx => value.is_ok(),
            };
            if !released {
                return ChildRunOutcome {
                    kind: ResultKind::Cancelled,
                    summary: "cancelled while it was held".to_string(),
                    changed_paths: Vec::new(),
                    artifact_refs: Vec::new(),
                    verification_state: VerificationState::Unverified,
                };
            }
            self.released.lock().expect("released").push(Instant::now());
            let mut changed_paths = Vec::new();
            if let (WorkspaceMode::IsolatedWrite, Some(path)) =
                (ctx.workspace_mode, self.write.as_deref())
            {
                let content = format!("written by {}\n", ctx.instruction);
                let target = ctx.workspace_root.join(path);
                if let Some(parent) = target.parent() {
                    std::fs::create_dir_all(parent).expect("child write parent");
                }
                std::fs::write(&target, &content).expect("child write");
                changed_paths.push(pet_harness::tasks::ChangedPath::added(
                    path,
                    pet_kernel::canonical::sha256_digest(content.as_bytes()),
                ));
            }
            ChildRunOutcome {
                kind: ResultKind::Committed,
                summary: "child finished after it was released".to_string(),
                changed_paths,
                artifact_refs: Vec::new(),
                verification_state: VerificationState::Unverified,
            }
        })
    }
}

impl ChildRunner for HeldRunner {
    fn pin(&self, _facts: &ChildSpawnFacts) -> Result<Option<Box<dyn ChildPlan>>, TaskError> {
        Ok(Some(Box::new(HeldPlan {
            started: Arc::clone(&self.started),
            waiting: Arc::clone(&self.waiting),
            released: Arc::clone(&self.released),
            write: self.write.clone(),
        })))
    }

    fn run(&self, ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async move {
            ChildRunOutcome {
                kind: ResultKind::Committed,
                summary: ctx.instruction,
                changed_paths: Vec::new(),
                artifact_refs: Vec::new(),
                verification_state: VerificationState::Unverified,
            }
        })
    }
}

struct CloseFixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    service: Arc<TaskService>,
    gate: Arc<HeldRunner>,
}

impl CloseFixture {
    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

fn close_fixture(label: &str, write: Option<&str>) -> CloseFixture {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    seed_connections(&store, connections_document());
    let gate = match write {
        Some(path) => HeldRunner::writing(path),
        None => HeldRunner::new(),
    };
    let as_runner: Arc<dyn ChildRunner> = Arc::clone(&gate) as Arc<dyn ChildRunner>;
    let service = TaskService::new(TaskConfig::new(4), as_runner, root.join("tasks"))
        .with_store(store.clone());
    CloseFixture {
        root,
        workspace,
        store,
        service,
        gate,
    }
}

fn request(task: &str, detach: bool) -> SpawnRequest {
    SpawnRequest {
        task: task.to_string(),
        workspace_mode: WorkspaceMode::IsolatedWrite,
        allowed_paths: Vec::new(),
        budget: TaskBudget::requests(2),
        deadline_ms: None,
        role_id: None,
        detach,
        origin: Default::default(),
    }
}

fn read_only_request(task: &str) -> SpawnRequest {
    SpawnRequest {
        workspace_mode: WorkspaceMode::ReadOnly,
        ..request(task, false)
    }
}

fn parent_spawn_tool_call(task: &str, workspace_mode: &str, detach: bool) -> Value {
    json!({
        "task": task,
        "workspaceMode": workspace_mode,
        "detach": detach,
        "budget": {"modelRequests": 2},
    })
}

fn parent_tool_registry(fixture: &CloseFixture) -> pet_kernel::ports::ToolRegistry {
    let bridge: Arc<dyn pet_tools::tasks::TaskControl> =
        Arc::new(pet_harness::tasks::TaskControlBridge::new(
            Arc::clone(&fixture.service),
            pet_harness::tasks::TaskWiring::default(),
        ));
    let mut tools = pet_tools::registry(&fixture.workspace);
    pet_tools::tasks::register_tools(&mut tools, bridge);
    tools
}

async fn run_parent_turn(
    fixture: &CloseFixture,
    provider: Arc<pet_providers::ScriptedProvider>,
    turn: &str,
    submission: &str,
    text: &str,
    child_close_idle_ms: Option<u64>,
) -> pet_loop::TurnReport {
    run_parent_turn_with_wall(
        fixture,
        provider,
        turn,
        submission,
        text,
        child_close_idle_ms,
        None,
    )
    .await
}

#[allow(clippy::too_many_arguments)]
async fn run_parent_turn_with_wall(
    fixture: &CloseFixture,
    provider: Arc<pet_providers::ScriptedProvider>,
    turn: &str,
    submission: &str,
    text: &str,
    child_close_idle_ms: Option<u64>,
    max_wall_clock_ms: Option<u64>,
) -> pet_loop::TurnReport {
    let source = Arc::new(StoreChildResults::new(fixture.store.clone()));
    run_parent_turn_with_source(
        fixture,
        provider,
        turn,
        submission,
        text,
        child_close_idle_ms,
        max_wall_clock_ms,
        None,
        source,
    )
    .await
}

#[allow(clippy::too_many_arguments)]
async fn run_parent_turn_with_source(
    fixture: &CloseFixture,
    provider: Arc<pet_providers::ScriptedProvider>,
    turn: &str,
    submission: &str,
    text: &str,
    child_close_idle_ms: Option<u64>,
    max_wall_clock_ms: Option<u64>,
    max_model_requests: Option<u64>,
    source: Arc<dyn ChildResultSource>,
) -> pet_loop::TurnReport {
    use pet_kernel::ports::PermissionMode;
    use pet_kernel::{AcceptOutcome, DedupKey};
    use pet_loop::{
        ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
        TurnControl, TurnRequest,
    };
    use pet_permission::PolicyConfig;

    let identity = identity_for(turn);
    fixture
        .store
        .record_turn_start(&identity, turn, Some(submission))
        .expect("turn recorded");
    fixture
        .service
        .begin_turn(turn, fixture.workspace.clone(), Some(32))
        .expect("the parent ledger");
    let mut config = LoopConfig {
        provider_id: provider.script().provider_id.clone(),
        model_id: provider.script().model_id.clone(),
        mode: PermissionMode::Interactive,
        interactive: true,
        ui_available: true,
        ..LoopConfig::default()
    };
    if let Some(ms) = child_close_idle_ms {
        config.child_close_idle_ms = ms;
    }
    config.budget.max_tokens = None;
    // A stated request ceiling is what makes a delivery find no round left to adopt with.
    config.budget.max_model_requests = max_model_requests;
    // A stated wall is the close wait's hard ceiling. The default here is only there so a
    // test that is not about the wall cannot be ended by the build's own number.
    config.budget.max_wall_clock_ms = max_wall_clock_ms.unwrap_or(600_000);
    config.wall_clock_explicit = true;
    let runner = pet_loop::TurnRunner::new(
        fixture.store.clone(),
        Arc::clone(&provider) as Arc<dyn pet_kernel::ports::Provider>,
        parent_tool_registry(fixture),
        PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&fixture.workspace), 1)
            .journal_root(&pet_kernel::paths::display_path(
                &fixture.root.join("store"),
            )),
        Arc::new(ProcessVerifier::new()),
        config,
    )
    .with_child_results(source);

    let payload = serde_json::json!({"text": text});
    let dedup = DedupKey::from_identity(&identity, submission);
    let receipt = match fixture
        .store
        .accept_submission(
            &dedup,
            &payload,
            &format!("receipt:{}", submission.replace(':', "-")),
            None,
        )
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
    };
    let request = TurnRequest {
        identity: identity.clone(),
        submission_id: submission.to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: text.to_string(),
        verification: None,
        attachments: Vec::new(),
    };
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    runner
        .run_turn(request, control)
        .await
        .expect("the parent turn runs")
}

async fn wait_row_state(store: &Store, turn: &str, task_id: &str, want: &str) {
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        let state = store
            .task_children(turn)
            .ok()
            .and_then(|rows| rows.into_iter().find(|row| row.task_id == task_id))
            .map(|row| row.state);
        if state.as_deref() == Some(want) {
            return;
        }
        assert!(
            Instant::now() < deadline,
            "task {task_id} never reached `{want}`: {state:?}"
        );
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
}

/// Waits for the service's in-memory slot to reflect a settlement the store already shows.
///
/// The store row is written before the slot is published, so reading only the row can catch
/// the half-second window where `merge_readiness` still (correctly) says `Pending`.
async fn wait_child_terminal(service: &TaskService, task_id: &str) {
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        if service
            .child(task_id)
            .is_some_and(|child| child.phase.is_terminal())
        {
            return;
        }
        assert!(
            Instant::now() < deadline,
            "task {task_id} never became terminal in the service"
        );
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
}

// ---------------------------------------------------------------------------
// ① one close budget: no second twenty-second wait at delivery time
// Five seconds leaves room for a loaded test runner without weakening that boundary.
const DELIVERY_WAIT_LIMIT: Duration = Duration::from_secs(5);
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_idle_ended_close_is_not_followed_by_a_second_merge_wait() {
    use pet_kernel::event::TerminalState;
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};

    let fixture = close_fixture("single-budget", Some("held.txt"));
    let turn = "turn:single-budget";
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![pet_providers::ScriptedToolCall {
            name: "task.spawn".to_string(),
            arguments: parent_spawn_tool_call("held writer", "isolated_write", false),
            delay_ms: None,
        }]),
        ScriptedTurn::text("answer with the child still running"),
    ])));

    let started = Instant::now();
    let report = run_parent_turn(
        &fixture,
        provider,
        turn,
        "submission:single-budget",
        "spawn a writer and deliver",
        Some(120),
    )
    .await;
    let elapsed = started.elapsed();

    assert!(
        elapsed < DELIVERY_WAIT_LIMIT,
        "the delivery must not open a second wait behind the close owner: {elapsed:?}"
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{:?}",
        report.reason_codes
    );
    assert!(
        report
            .terminal_event
            .payload
            .to_string()
            .contains("quiescence_pending"),
        "the still-running child is named as pending: {}",
        report.terminal_event.payload
    );
    assert!(
        !fixture.workspace.join("held.txt").exists(),
        "a child that has not settled has nothing to merge"
    );
    let rows = fixture.store.task_children(turn).expect("children");
    assert_eq!(rows.len(), 1, "{rows:?}");
    assert_eq!(
        rows[0].state, "running",
        "the close wait timed out, so the child is still running"
    );
    assert!(
        fixture
            .store
            .task_results(turn)
            .expect("results")
            .is_empty(),
        "an unsettled child wrote no result row"
    );
    assert_eq!(
        fixture.gate.started_count(),
        1,
        "the child really ran; the close wait was not skipped for a frozen fixture"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// ② a late result is adopted before it can merge
// ---------------------------------------------------------------------------

/// The close also ends when the turn's own wall clock runs out, not only on idle. That ending
/// must not be replaced by a delivery-time wait either.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_wall_ended_close_is_not_followed_by_a_second_merge_wait() {
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};

    let fixture = close_fixture("wall-budget", Some("held.txt"));
    let turn = "turn:wall-budget";
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![pet_providers::ScriptedToolCall {
            name: "task.spawn".to_string(),
            arguments: parent_spawn_tool_call("held writer", "isolated_write", false),
            delay_ms: None,
        }]),
        ScriptedTurn::text("answer with the child still running"),
    ])));
    let started = Instant::now();
    // The idle bound is far away on purpose: only the stated wall can end this close.
    let report = run_parent_turn_with_wall(
        &fixture,
        provider,
        turn,
        "submission:wall-budget",
        "spawn a writer and deliver under a wall clock",
        Some(10_000),
        // Leave room for the first request and task spawn under a loaded test runner. A
        // shorter wall can expire before the child exists, which tests a different path.
        Some(2_000),
    )
    .await;
    let elapsed = started.elapsed();

    assert!(
        elapsed < DELIVERY_WAIT_LIMIT,
        "a wall-ended close must not be followed by a second wait: {elapsed:?}"
    );
    assert!(
        !fixture.workspace.join("held.txt").exists(),
        "the child has not settled, so nothing may be merged"
    );
    let rows = fixture.store.task_children(turn).expect("children");
    assert_eq!(rows.len(), 1, "{rows:?}");
    assert_eq!(
        rows[0].state, "running",
        "the wall ended the close, not the child"
    );
    assert_ne!(
        report.terminal_state,
        pet_kernel::event::TerminalState::Completed,
        "a turn whose child is still running does not claim completion: {:?}",
        report.reason_codes
    );
    fixture.cleanup();
}
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_unadopted_settled_result_is_changed_and_is_not_merged() {
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};

    let fixture = close_fixture("adopt-first", Some("adopted.txt"));
    let turn = "turn:adopt-first";
    let identity = identity_for(turn);
    // The turn really answered first: that published answer is the fact that makes any later
    // settlement "not seen" rather than "nothing to adopt".
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("an answer produced before the child existed"),
    ])));
    let first = run_parent_turn(
        &fixture,
        provider,
        turn,
        "submission:adopt-first",
        "answer before spawning",
        None,
    )
    .await;
    assert_eq!(
        first.terminal_state,
        pet_kernel::event::TerminalState::DeliveredUnverified,
        "{:?}",
        first.reason_codes
    );

    // A settled read-only result is not a merge input: it cannot make the delivery Changed,
    // because there is no tree write it could have been merged under.
    let parent = ParentScope::turn(turn, "session:parent", fixture.workspace.clone(), 32);
    let reader = fixture
        .service
        .spawn(&parent, read_only_request("read-only child"))
        .await
        .expect("spawn read-only");
    fixture.gate.release("read-only child").await;
    wait_row_state(&fixture.store, turn, &reader.task_id, "settled").await;
    wait_child_terminal(&fixture.service, &reader.task_id).await;
    assert!(
        matches!(
            fixture.service.merge_readiness(&identity),
            Ok(MergeReadiness::Ready(None))
        ),
        "a read-only result has nothing to merge and must not be reported as Changed"
    );

    // The child is spawned and settles after that answer; no request has adopted it.
    let receipt = fixture
        .service
        .spawn(&parent, request("child bytes", false))
        .await
        .expect("spawn");
    fixture.gate.release("child bytes").await;
    wait_row_state(&fixture.store, turn, &receipt.task_id, "settled").await;
    wait_child_terminal(&fixture.service, &receipt.task_id).await;

    match fixture
        .service
        .merge_readiness(&identity)
        .expect("readiness")
    {
        MergeReadiness::Changed {
            task_id,
            result_revision,
        } => {
            assert_eq!(task_id, receipt.task_id);
            assert_eq!(result_revision, 1);
        }
        other => panic!("a settled result no request adopted must be Changed: {other:?}"),
    }
    let error = fixture
        .service
        .prepare_merge(&identity)
        .await
        .expect_err("the unadopted result is not merged");
    assert!(
        error.contains("has not been adopted"),
        "the refusal says why: {error}"
    );
    assert!(
        !fixture.workspace.join("adopted.txt").exists(),
        "preparing a merge must not write, and a Changed result is not prepared at all"
    );

    // The result is still offered to the next request: `Changed` did not consume it.
    let source = StoreChildResults::new(fixture.store.clone());
    let scope = turn_scope(turn);
    let adoption = source
        .adopted_for_turn(&scope)
        .expect("the result is still offered for adoption");
    assert!(
        adoption
            .text
            .contains("child finished after it was released"),
        "the adoption block carries the child's summary: {}",
        adoption.text
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_adopted_result_merges_through_the_real_task_spawn_chain() {
    use pet_kernel::event::TerminalState;
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};

    let fixture = close_fixture("adopt-then-merge", Some("adopted.txt"));
    let turn = "turn:adopt-then-merge";
    let parent = ParentScope::turn(turn, "session:parent", fixture.workspace.clone(), 32);
    let receipt = fixture
        .service
        .spawn(&parent, request("child bytes", false))
        .await
        .expect("spawn");
    fixture.gate.release("child bytes").await;
    wait_row_state(&fixture.store, turn, &receipt.task_id, "settled").await;
    wait_child_terminal(&fixture.service, &receipt.task_id).await;

    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("answer after reading the child result"),
    ])));
    let report = run_parent_turn(
        &fixture,
        Arc::clone(&provider),
        turn,
        "submission:adopt-then-merge",
        "deliver the child's result",
        None,
    )
    .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{:?}",
        report.reason_codes
    );
    let requests = provider.requests();
    assert_eq!(requests.len(), 1, "{requests:?}");
    assert!(
        requests[0].messages.iter().any(|message| message
            .text
            .contains("child finished after it was released")),
        "the request that answered carried the adoption block"
    );
    assert_eq!(
        std::fs::read_to_string(fixture.workspace.join("adopted.txt")).expect("merged file"),
        "written by child bytes\n",
        "the adopted result is merged through task.spawn -> bridge -> prepare_merge -> task.merge"
    );
    let results = fixture.store.task_results(turn).expect("results");
    let row = results
        .iter()
        .find(|row| row.task_id == receipt.task_id)
        .expect("the result row");
    assert!(
        row.consumed_at.is_some(),
        "the merge consumed exactly the result the answer saw: {row:?}"
    );
    assert!(
        matches!(
            fixture.service.merge_readiness(&identity_for(turn)),
            Ok(MergeReadiness::Ready(None))
        ),
        "a consumed result offers nothing more to merge"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// ③ the prompt's four-line cap does not truncate counts or pending detail
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn every_must_join_child_is_counted_and_named_past_the_prompt_cap() {
    let fixture = close_fixture("count-cap", None);
    let turn = "turn:count-cap";
    fixture
        .store
        .record_turn_start(&identity_for(turn), turn, Some("submission:count-cap"))
        .expect("turn recorded");
    fixture
        .service
        .begin_turn(turn, fixture.workspace.clone(), Some(32))
        .expect("the parent ledger");
    let parent = ParentScope::turn(turn, "session:parent", fixture.workspace.clone(), 32);
    let mut ids = Vec::new();
    // Four may run at once and the rest queue; all six still hold the delivery join.
    for index in 0..6 {
        let receipt = fixture
            .service
            .spawn(&parent, request(&format!("held child {index}"), false))
            .await
            .expect("spawn");
        ids.push(receipt.task_id);
    }
    let deadline = Instant::now() + Duration::from_secs(10);
    while fixture
        .store
        .task_children(turn)
        .map_or(0, |rows| rows.len())
        < 6
    {
        assert!(
            Instant::now() < deadline,
            "six child rows were never recorded: {:?}",
            fixture.store.task_children(turn)
        );
        tokio::time::sleep(Duration::from_millis(5)).await;
    }

    let source = StoreChildResults::new(fixture.store.clone());
    let scope = turn_scope(turn);
    assert_eq!(
        source.still_running(&scope),
        6,
        "the running count is not bounded by the prompt's line cap"
    );
    let pending = source.pending_children(&scope);
    assert_eq!(
        pending.len(),
        6,
        "every must-join child is named: {pending:?}"
    );
    for id in &ids {
        assert!(
            pending.iter().any(|child| &child.task_id == id),
            "the pending detail still names {id}"
        );
    }
    let coordinates = source
        .progress_coordinates(&scope)
        .expect("the prompt block still exists");
    let lines = coordinates
        .lines()
        .filter(|line| line.starts_with("- `"))
        .count();
    assert_eq!(
        lines, 4,
        "the prompt coordinate block keeps its four-line cap: {coordinates}"
    );
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// ④ failed child-state / pending / result reads during close are not ChildrenClosed
// ---------------------------------------------------------------------------

fn unavailable_result_adoption() -> ChildAdoption {
    ChildAdoption {
        text: "## Subtask results temporarily unavailable\n\nThe durable subtask results \
               could not be read (injected read failure). No result is reported as empty or \
               complete, nothing was marked read, and the next request tries again."
            .to_string(),
        refs: Vec::new(),
    }
}

/// Every read the closing wait makes fails exactly as a `join_states` / `pending` / `result`
/// error does: `still_running` is 0, pending is empty and the result block is an unavailable
/// diagnostic with no refs.
struct UnavailableCloseSource {
    inner: StoreChildResults,
}

impl ChildResultSource for UnavailableCloseSource {
    fn adopted_for_turn(&self, _scope: &ChildTurnScope) -> Option<ChildAdoption> {
        Some(unavailable_result_adoption())
    }

    fn accepted(&self, scope: &ChildTurnScope, refs: &[String]) {
        self.inner.accepted(scope, refs);
    }

    fn still_running(&self, _scope: &ChildTurnScope) -> u64 {
        0
    }

    fn pending_children(&self, _scope: &ChildTurnScope) -> Vec<ChildPending> {
        Vec::new()
    }
}

/// The first close-wait call of each child read fails; everything after delegates to the real
/// source. Request assembly calls `adopted_for_turn` before the close wait, so the failure
/// window opens at the first `still_running` call (the close wait's first read).
struct FailOnceCloseSource {
    inner: StoreChildResults,
    in_close: AtomicBool,
    failed_running: AtomicBool,
    failed_pending: AtomicBool,
    failed_result: AtomicBool,
}

impl ChildResultSource for FailOnceCloseSource {
    fn adopted_for_turn(&self, scope: &ChildTurnScope) -> Option<ChildAdoption> {
        if self.in_close.load(Ordering::SeqCst) && !self.failed_result.swap(true, Ordering::SeqCst)
        {
            return Some(unavailable_result_adoption());
        }
        self.inner.adopted_for_turn(scope)
    }

    fn accepted(&self, scope: &ChildTurnScope, refs: &[String]) {
        self.inner.accepted(scope, refs);
    }

    fn still_running(&self, scope: &ChildTurnScope) -> u64 {
        if !self.in_close.swap(true, Ordering::SeqCst)
            && !self.failed_running.swap(true, Ordering::SeqCst)
        {
            return 0;
        }
        self.inner.still_running(scope)
    }

    fn pending_children(&self, scope: &ChildTurnScope) -> Vec<ChildPending> {
        if self.in_close.load(Ordering::SeqCst) && !self.failed_pending.swap(true, Ordering::SeqCst)
        {
            return Vec::new();
        }
        self.inner.pending_children(scope)
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_unreadable_close_state_is_reported_unconfirmed_not_children_closed() {
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};

    let fixture = close_fixture("close-read-failure", Some("held.txt"));
    let turn = "turn:close-read-failure";
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![pet_providers::ScriptedToolCall {
            name: "task.spawn".to_string(),
            arguments: parent_spawn_tool_call("held writer", "isolated_write", false),
            delay_ms: None,
        }]),
        ScriptedTurn::text("answer with an unreadable child state"),
    ])));
    let source = Arc::new(UnavailableCloseSource {
        inner: StoreChildResults::new(fixture.store.clone()),
    });
    let report = run_parent_turn_with_source(
        &fixture,
        provider,
        turn,
        "submission:close-read-failure",
        "spawn a writer and deliver while close reads fail",
        Some(80),
        None,
        None,
        source,
    )
    .await;
    let payload = report.terminal_event.payload.to_string();
    assert!(
        payload.contains("quiescence_pending"),
        "a failed close read must not be judged ChildrenClosed: {payload}"
    );
    assert!(
        payload.contains("unconfirmed") || payload.contains("could not be confirmed"),
        "the terminal says the child state is unconfirmed: {payload}"
    );
    assert!(
        !fixture.workspace.join("held.txt").exists(),
        "the held child has not settled"
    );
    let rows = fixture.store.task_children(turn).expect("children");
    assert_eq!(rows.len(), 1, "{rows:?}");
    assert_eq!(rows[0].state, "running", "the child is still running");
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_close_read_failure_recovers_within_the_budget_and_names_the_child() {
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};

    let fixture = close_fixture("close-read-recovery", Some("held.txt"));
    let turn = "turn:close-read-recovery";
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![pet_providers::ScriptedToolCall {
            name: "task.spawn".to_string(),
            arguments: parent_spawn_tool_call("held writer", "isolated_write", false),
            delay_ms: None,
        }]),
        ScriptedTurn::text("answer after the close read recovers"),
    ])));
    let source = Arc::new(FailOnceCloseSource {
        inner: StoreChildResults::new(fixture.store.clone()),
        in_close: AtomicBool::new(false),
        failed_running: AtomicBool::new(false),
        failed_pending: AtomicBool::new(false),
        failed_result: AtomicBool::new(false),
    });
    let report = run_parent_turn_with_source(
        &fixture,
        provider,
        turn,
        "submission:close-read-recovery",
        "spawn a writer and deliver while the first close read fails",
        Some(80),
        None,
        None,
        source,
    )
    .await;
    let rows = fixture.store.task_children(turn).expect("children");
    assert_eq!(rows.len(), 1, "{rows:?}");
    let child_id = rows[0].task_id.clone();
    let payload = report.terminal_event.payload.to_string();
    assert!(
        payload.contains("quiescence_pending"),
        "the recovered read still names the pending child instead of closing as ChildrenClosed: {payload}"
    );
    assert!(
        payload.contains(&child_id),
        "the pending child is named after recovery: {payload}"
    );
    fixture.cleanup();
}

use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};

// ---------------------------------------------------------------------------
// ⑤ budget stop: one non-blocking child/merge closure, explicit pending/partial
// ---------------------------------------------------------------------------

struct SecondCallChild {
    gate: Arc<HeldRunner>,
    service: Arc<TaskService>,
    store: Store,
    turn: String,
    instruction: String,
}

enum SecondCallAction {
    Child(SecondCallChild),
    Exec {
        store: Store,
        identity: Identity,
        task_id: String,
    },
    Reply {
        store: Store,
        identity: Identity,
        sender: Box<Identity>,
        task_id: String,
        turn: String,
    },
    Resume {
        service: Arc<TaskService>,
        gate: Arc<HeldRunner>,
        store: Store,
        turn: String,
        instruction: String,
    },
}

struct BudgetChildProvider {
    turns: Mutex<std::collections::VecDeque<pet_providers::ScriptedTurn>>,
    calls: std::sync::atomic::AtomicUsize,
    on_first: Option<SecondCallAction>,
    on_second: Option<SecondCallAction>,
}

impl BudgetChildProvider {
    fn new(
        turns: Vec<pet_providers::ScriptedTurn>,
        on_second: Option<SecondCallChild>,
    ) -> Arc<BudgetChildProvider> {
        Self::with_action(turns, on_second.map(SecondCallAction::Child))
    }

    fn with_action(
        turns: Vec<pet_providers::ScriptedTurn>,
        on_second: Option<SecondCallAction>,
    ) -> Arc<BudgetChildProvider> {
        Arc::new(BudgetChildProvider {
            turns: Mutex::new(turns.into()),
            calls: std::sync::atomic::AtomicUsize::new(0),
            on_first: None,
            on_second,
        })
    }

    fn with_resume_on_first(
        turns: Vec<pet_providers::ScriptedTurn>,
        resume: SecondCallAction,
    ) -> Arc<BudgetChildProvider> {
        Arc::new(BudgetChildProvider {
            turns: Mutex::new(turns.into()),
            calls: std::sync::atomic::AtomicUsize::new(0),
            on_first: Some(resume),
            on_second: None,
        })
    }

    fn call_count(&self) -> usize {
        self.calls.load(Ordering::SeqCst)
    }
}

impl pet_kernel::ports::Provider for BudgetChildProvider {
    fn provider_id(&self) -> &str {
        "provider:budget-child"
    }

    fn default_model_id(&self) -> &str {
        "budget-child-model"
    }

    fn model_limits(&self) -> Option<pet_kernel::ports::ModelLimits> {
        Some(pet_kernel::ports::ModelLimits::declared(131_072, 4_096).expect("model limits"))
    }

    fn model_capabilities(&self) -> Option<pet_kernel::ports::ModelCapabilities> {
        Some(pet_kernel::ports::ModelCapabilities::declared(
            self.model_limits().expect("limits"),
            pet_kernel::ports::CapabilityState::Supported,
            pet_kernel::ports::CapabilityState::Supported,
            pet_kernel::ports::CapabilityState::Unknown,
        ))
    }

    fn stream<'a>(
        &'a self,
        _request: pet_kernel::ports::ProviderRequest,
        sink: &'a mut dyn pet_kernel::ports::ProviderSink,
        _cancel: CancelToken,
    ) -> pet_kernel::ports::BoxFut<
        'a,
        Result<pet_kernel::ports::ProviderOutcome, pet_kernel::ports::ProviderError>,
    > {
        let call = self.calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst) + 1;
        Box::pin(async move {
            if call == 1 {
                if let Some(SecondCallAction::Resume {
                    service,
                    gate,
                    store,
                    turn,
                    instruction,
                }) = self.on_first.as_ref()
                {
                    let task_id = store
                        .task_children(turn)
                        .ok()
                        .and_then(|rows| rows.first().map(|row| row.task_id.clone()))
                        .expect("the spawn created a child row");
                    service
                        .resume_child(turn, "session:parent", &task_id, instruction)
                        .await
                        .expect("resume accepted");
                    gate.release(instruction).await;
                    let deadline = Instant::now() + Duration::from_secs(10);
                    loop {
                        let settled = store
                            .task_results(turn)
                            .map(|rows| {
                                rows.iter()
                                    .any(|row| row.task_id == task_id && row.result_revision >= 2)
                            })
                            .unwrap_or(false)
                            && service
                                .child(&task_id)
                                .is_some_and(|child| child.phase.is_terminal());
                        if settled {
                            break;
                        }
                        assert!(
                            Instant::now() < deadline,
                            "the resumed child never settled its second generation"
                        );
                        tokio::time::sleep(Duration::from_millis(5)).await;
                    }
                }
            }
            if call == 2 {
                match self.on_second.as_ref() {
                    Some(SecondCallAction::Child(second)) => {
                        second.gate.release(&second.instruction).await;
                        let deadline = Instant::now() + Duration::from_secs(10);
                        loop {
                            let task_id = second
                                .store
                                .task_children(&second.turn)
                                .ok()
                                .and_then(|rows| rows.first().map(|row| row.task_id.clone()));
                            if let Some(task_id) = task_id {
                                if second
                                    .service
                                    .child(&task_id)
                                    .is_some_and(|child| child.phase.is_terminal())
                                {
                                    break;
                                }
                            }
                            assert!(
                                Instant::now() < deadline,
                                "the must-join child never became terminal"
                            );
                            tokio::time::sleep(Duration::from_millis(5)).await;
                        }
                    }
                    Some(SecondCallAction::Exec {
                        store,
                        identity,
                        task_id,
                    }) => {
                        let journal = StoreBackgroundJournal::new(store.clone());
                        let revision = journal
                            .started(&ExecStartRecord {
                                identity: identity.clone(),
                                task_id: task_id.clone(),
                                program: "worker".to_string(),
                                args: Vec::new(),
                                cwd: std::env::temp_dir().display().to_string(),
                            })
                            .expect("exec started")
                            .revision;
                        journal
                            .ended(&ExecEndedRecord {
                                identity: identity.clone(),
                                task_id: task_id.clone(),
                                revision,
                                program: "worker".to_string(),
                                status: "completed",
                                exit_code: Some(0),
                                stop_reason: None,
                                stdout_ref: None,
                                stderr_ref: None,
                            })
                            .expect("exec ended");
                    }
                    Some(SecondCallAction::Reply {
                        store,
                        identity,
                        sender,
                        task_id,
                        turn,
                    }) => {
                        TaskMessages::new(store.clone())
                            .response(&ResponseRecord {
                                sender: sender.as_ref().clone(),
                                identity: identity.clone(),
                                task_id: task_id.clone(),
                                run_generation: 1,
                                response_kind: "finding".to_string(),
                                summary: "child finding".to_string(),
                                message: "the child reported a finding".to_string(),
                                parent_turn_id: turn.clone(),
                                operation_id: Some("op:child-reply".to_string()),
                            })
                            .expect("response written");
                    }
                    Some(SecondCallAction::Resume { .. }) | None => {}
                }
            }
            let turn = self
                .turns
                .lock()
                .expect("script")
                .pop_front()
                .expect("the script answers every request");
            if let Some(message) = turn.fail.clone() {
                return Err(pet_kernel::ports::ProviderError::new(
                    turn.fail_class
                        .unwrap_or(pet_kernel::ports::ProviderErrorClass::Internal),
                    message,
                ));
            }
            let mut tool_calls = Vec::new();
            for (index, call) in turn.tool_calls.iter().enumerate() {
                let draft = pet_kernel::ports::ToolCallDraft {
                    call_index: index as u32,
                    tool_name: call.name.clone(),
                    arguments: call.arguments.clone(),
                };
                sink.on_tool_call(draft.clone());
                tool_calls.push(draft);
            }
            if !turn.text.is_empty() {
                sink.on_text(&turn.text);
            }
            let usage = pet_kernel::ports::Usage::reported(10, 10);
            sink.on_usage(usage.clone());
            Ok(pet_kernel::ports::ProviderOutcome {
                finish_reason: if tool_calls.is_empty() {
                    pet_kernel::ports::FinishReason::Stop
                } else {
                    pet_kernel::ports::FinishReason::ToolUse
                },
                usage,
                text: turn.text,
                reasoning: String::new(),
                tool_calls,
                attempts: 1,
            })
        })
    }
}

fn budget_verification(file: &Path, expected: &str) -> pet_kernel::VerifySpec {
    let display_file = pet_kernel::paths::display_path(file);
    let command = if cfg!(windows) {
        vec![
            "cmd".to_string(),
            "/c".to_string(),
            "type".to_string(),
            pet_kernel::paths::native_path(&display_file),
        ]
    } else {
        vec![
            "cat".to_string(),
            pet_kernel::paths::native_path(&display_file),
        ]
    };
    pet_kernel::VerifySpec {
        mode: pet_kernel::VerifyMode::Command,
        command,
        cwd: file.parent().expect("parent").to_path_buf(),
        expect_exit_code: 0,
        expect_file: Some(file.to_path_buf()),
        expect_digest: Some(pet_kernel::canonical::sha256_digest(expected.as_bytes())),
        artifacts: Vec::new(),
    }
}

async fn run_parent_turn_at_request_budget(
    fixture: &CloseFixture,
    provider: Arc<dyn pet_kernel::ports::Provider>,
    turn: &str,
    submission: &str,
    text: &str,
    verification: pet_kernel::VerifySpec,
) -> pet_loop::TurnReport {
    let source = Arc::new(StoreChildResults::new(fixture.store.clone()));
    run_parent_turn_at_request_budget_with_bind(
        fixture,
        provider,
        turn,
        submission,
        text,
        verification,
        move |runner| runner.with_child_results(source),
    )
    .await
}

fn production_async_inputs(fixture: &CloseFixture) -> Arc<AsyncInputs> {
    Arc::new(AsyncInputs::new(
        fixture.store.clone(),
        Arc::clone(&fixture.service),
        Arc::new(BackgroundProcesses::new()),
    ))
}

async fn run_parent_turn_at_request_budget_with_inputs(
    fixture: &CloseFixture,
    provider: Arc<dyn pet_kernel::ports::Provider>,
    turn: &str,
    submission: &str,
    text: &str,
    verification: pet_kernel::VerifySpec,
    inputs: Arc<AsyncInputs>,
) -> pet_loop::TurnReport {
    run_parent_turn_at_request_budget_with_bind(
        fixture,
        provider,
        turn,
        submission,
        text,
        verification,
        move |runner| {
            runner
                .with_child_results(inputs.child_results())
                .with_async_inputs(inputs.async_inputs())
        },
    )
    .await
}

async fn run_parent_turn_at_request_budget_with_bind(
    fixture: &CloseFixture,
    provider: Arc<dyn pet_kernel::ports::Provider>,
    turn: &str,
    submission: &str,
    text: &str,
    verification: pet_kernel::VerifySpec,
    bind: impl FnOnce(pet_loop::TurnRunner) -> pet_loop::TurnRunner,
) -> pet_loop::TurnReport {
    use pet_kernel::ports::PermissionMode;
    use pet_kernel::{AcceptOutcome, DedupKey};
    use pet_loop::{
        ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
        TurnControl, TurnRequest,
    };
    use pet_permission::PolicyConfig;

    let identity = identity_for(turn);
    fixture
        .store
        .record_turn_start(&identity, turn, Some(submission))
        .expect("turn recorded");
    fixture
        .service
        .begin_turn(turn, fixture.workspace.clone(), Some(32))
        .expect("the parent ledger");
    let mut config = LoopConfig {
        provider_id: "provider:budget-child".to_string(),
        model_id: "budget-child-model".to_string(),
        mode: PermissionMode::Interactive,
        interactive: true,
        ui_available: true,
        ..LoopConfig::default()
    };
    config.budget.max_tokens = None;
    config.budget.max_model_requests = Some(2);
    config.budget.max_wall_clock_ms = 600_000;
    config.wall_clock_explicit = true;
    let runner = bind(pet_loop::TurnRunner::new(
        fixture.store.clone(),
        provider,
        parent_tool_registry(fixture),
        PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&fixture.workspace), 1)
            .journal_root(&pet_kernel::paths::display_path(
                &fixture.root.join("store"),
            )),
        Arc::new(ProcessVerifier::new()),
        config,
    ));
    let payload = serde_json::json!({"text": text});
    let dedup = DedupKey::from_identity(&identity, submission);
    let receipt = match fixture
        .store
        .accept_submission(
            &dedup,
            &payload,
            &format!("receipt:{}", submission.replace(':', "-")),
            None,
        )
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
    };
    let request = TurnRequest {
        identity: identity.clone(),
        submission_id: submission.to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: text.to_string(),
        verification: Some(verification),
        attachments: Vec::new(),
    };
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    runner
        .run_turn(request, control)
        .await
        .expect("the parent turn runs")
}

fn delivery_event(fixture: &CloseFixture) -> Value {
    fixture
        .store
        .read_all_events("session:parent", "branch:main")
        .expect("events")
        .into_iter()
        .find(|event| event.category == pet_kernel::event::Category::Delivery)
        .map(|event| event.payload)
        .expect("delivery event")
}

/// A must-join result that lands after the last allowed work request was built, while that
/// request reaches the request ceiling with a non-empty Stop, cannot be adopted without
/// another model request. The budget close must not deliver the old answer as complete: it
/// names the unabsorbed result as pending and marks the delivery partial, while keeping the
/// independent verification of the parent's own condition.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn budget_stop_with_unabsorbed_must_join_result_is_partial_and_pending() {
    use pet_kernel::event::TerminalState;
    use pet_kernel::Verdict;

    let fixture = close_fixture("budget-unabsorbed", Some("child.txt"));
    let turn = "turn:budget-unabsorbed";
    let parent_file = fixture.workspace.join("report.txt");
    let provider = BudgetChildProvider::new(
        vec![
            ScriptedTurn::tool_use(vec![
                ScriptedToolCall {
                    name: "task.spawn".to_string(),
                    arguments: parent_spawn_tool_call("child writes", "isolated_write", false),
                    delay_ms: None,
                },
                ScriptedToolCall {
                    name: "fs.write".to_string(),
                    arguments: json!({
                        "path": pet_kernel::paths::display_path(&parent_file),
                        "content": "parent ready",
                    }),
                    delay_ms: None,
                },
            ]),
            ScriptedTurn::text("parent final answer"),
        ],
        Some(SecondCallChild {
            gate: Arc::clone(&fixture.gate),
            service: Arc::clone(&fixture.service),
            store: fixture.store.clone(),
            turn: turn.to_string(),
            instruction: "child writes".to_string(),
        }),
    );
    let verification = budget_verification(&parent_file, "parent ready");
    let report = run_parent_turn_at_request_budget(
        &fixture,
        Arc::clone(&provider) as Arc<dyn pet_kernel::ports::Provider>,
        turn,
        "submission:budget-unabsorbed",
        "write the parent file and use the child result",
        verification,
    )
    .await;

    assert_eq!(provider.call_count(), 2, "no extra ordinary model request");
    assert_eq!(report.model_calls, 2, "{report:?}");
    assert_eq!(
        std::fs::read_to_string(&parent_file).expect("parent file"),
        "parent ready"
    );
    let rows = fixture.store.task_children(turn).expect("children");
    assert_eq!(rows.len(), 1, "{rows:?}");
    let child_id = rows[0].task_id.clone();
    assert_eq!(rows[0].state, "settled", "{rows:?}");
    let results = fixture.store.task_results(turn).expect("results");
    assert_eq!(results.len(), 1, "{results:?}");
    assert!(
        results[0].consumed_at.is_none(),
        "an unadopted result must not be consumed without a request that saw it: {:?}",
        results[0]
    );
    assert!(
        !fixture.workspace.join("child.txt").exists(),
        "an unadopted result cannot be merged under the old answer"
    );

    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "the independent verification still decides the turn: {:?}",
        report.reason_codes
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    assert_eq!(report.reason_codes[0].code, "completed_verified");
    let delivery = delivery_event(&fixture);
    assert_eq!(
        delivery["partial"], true,
        "the old answer must not be delivered as complete while its child result is unabsorbed"
    );
    let pending: Vec<&str> = delivery["pendingItems"]
        .as_array()
        .expect("delivery pending items")
        .iter()
        .filter_map(Value::as_str)
        .collect();
    assert!(
        pending
            .iter()
            .any(|item| item.contains(&child_id) || item.contains("unabsorbed")),
        "the delivery names the unabsorbed child result: {pending:?}"
    );
    let terminal_pending: Vec<&str> = report.terminal_event.payload["pendingItems"]
        .as_array()
        .expect("terminal pending items")
        .iter()
        .filter_map(Value::as_str)
        .collect();
    assert!(
        terminal_pending
            .iter()
            .any(|item| item.contains(&child_id) || item.contains("unabsorbed")),
        "the terminal names the unabsorbed child result: {terminal_pending:?}"
    );
    let evidence = fixture
        .store
        .read_all_events("session:parent", "branch:main")
        .expect("events")
        .into_iter()
        .find(|event| event.category == pet_kernel::event::Category::VerificationEvidence)
        .expect("verification evidence");
    assert_eq!(evidence.payload["verdict"], "verified");
    fixture.cleanup();
}

/// A must-join result already adopted by the work request is ready to merge when the budget
/// stop lands on the answer. The budget close executes that ready merge once without an
/// extra model request, so the independent verification judges the merged tree.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn budget_stop_merges_an_adopted_must_join_result_before_verification() {
    use pet_kernel::event::TerminalState;
    use pet_kernel::Verdict;

    let fixture = close_fixture("budget-merge-ready", Some("adopted.txt"));
    let turn = "turn:budget-merge-ready";
    let parent_file = fixture.workspace.join("report.txt");
    let merged_file = fixture.workspace.join("adopted.txt");
    let parent = ParentScope::turn(turn, "session:parent", fixture.workspace.clone(), 32);
    let receipt = fixture
        .service
        .spawn(&parent, request("child bytes", false))
        .await
        .expect("spawn");
    fixture.gate.release("child bytes").await;
    wait_row_state(&fixture.store, turn, &receipt.task_id, "settled").await;
    wait_child_terminal(&fixture.service, &receipt.task_id).await;

    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({
                "path": pet_kernel::paths::display_path(&parent_file),
                "content": "parent ready",
            }),
            delay_ms: None,
        }]),
        ScriptedTurn::text("parent final answer"),
    ])));
    let verification = budget_verification(&merged_file, "written by child bytes\n");
    let report = run_parent_turn_at_request_budget(
        &fixture,
        Arc::clone(&provider) as Arc<dyn pet_kernel::ports::Provider>,
        turn,
        "submission:budget-merge-ready",
        "deliver the adopted child result",
        verification,
    )
    .await;

    assert_eq!(provider.call_count(), 2, "no extra ordinary model request");
    assert_eq!(report.model_calls, 2, "{report:?}");
    assert_eq!(
        std::fs::read_to_string(&merged_file).expect("merged child file"),
        "written by child bytes\n",
        "the budget close merges the adopted result before delivery"
    );
    assert_eq!(
        std::fs::read_to_string(&parent_file).expect("parent file"),
        "parent ready"
    );
    let results = fixture.store.task_results(turn).expect("results");
    assert!(
        results
            .iter()
            .all(|row| row.task_id != receipt.task_id || row.consumed_at.is_some()),
        "the adopted result is consumed by the merge: {results:?}"
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "the verification sees the merged tree and completes: {:?}",
        report.reason_codes
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    assert_eq!(report.reason_codes[0].code, "completed_verified");
    let delivery = delivery_event(&fixture);
    assert_eq!(
        delivery["partial"], false,
        "a merged and verified delivery has nothing pending: {delivery}"
    );
    let pending: Vec<&str> = delivery
        .get("pendingItems")
        .and_then(Value::as_array)
        .map(|items| items.iter().filter_map(Value::as_str).collect())
        .unwrap_or_default();
    assert!(
        pending.iter().all(|item| !item.contains(&receipt.task_id)),
        "the merged child is no longer pending: {pending:?}"
    );
    fixture.cleanup();
}

fn pending_of(payload: &Value) -> Vec<String> {
    payload
        .get("pendingItems")
        .and_then(Value::as_array)
        .map(|items| {
            items
                .iter()
                .filter_map(Value::as_str)
                .map(str::to_string)
                .collect()
        })
        .unwrap_or_default()
}

fn async_consumed_receipts(store: &Store) -> Vec<String> {
    store
        .read_all_events("session:parent", "branch:main")
        .expect("events")
        .into_iter()
        .filter(|event| {
            event.category == pet_kernel::event::Category::Branch
                && event.payload.get("kind").and_then(Value::as_str) == Some("async_consumed")
        })
        .filter_map(|event| {
            event
                .payload
                .get("receipt")
                .and_then(Value::as_str)
                .map(str::to_string)
        })
        .collect()
}

fn dummy_parent_call(parent_file: &Path) -> ScriptedToolCall {
    ScriptedToolCall {
        name: "fs.write".to_string(),
        arguments: json!({
            "path": pet_kernel::paths::display_path(parent_file),
            "content": "second work request must not run",
        }),
        delay_ms: None,
    }
}

async fn second_call_child(
    fixture: &CloseFixture,
    turn: &str,
    instruction: &str,
) -> SecondCallChild {
    SecondCallChild {
        gate: Arc::clone(&fixture.gate),
        service: Arc::clone(&fixture.service),
        store: fixture.store.clone(),
        turn: turn.to_string(),
        instruction: instruction.to_string(),
    }
}

/// A budget stop with no non-empty prior answer asks one wrap-up request; without a child
/// result the delivery is the verified answer and nothing is pending.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn budget_wrap_up_without_prior_answer_delivers_verified_answer() {
    use pet_kernel::event::TerminalState;
    use pet_kernel::Verdict;

    let fixture = close_fixture("wrapup-base", None);
    let turn = "turn:wrapup-base";
    let parent_file = fixture.workspace.join("report.txt");
    let provider = BudgetChildProvider::new(
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({
                    "path": pet_kernel::paths::display_path(&parent_file),
                    "content": "parent ready",
                }),
                delay_ms: None,
            }]),
            ScriptedTurn::tool_use(vec![dummy_parent_call(&parent_file)]),
            ScriptedTurn::text("fresh wrap-up answer"),
        ],
        None,
    );
    let inputs = production_async_inputs(&fixture);
    let verification = budget_verification(&parent_file, "parent ready");
    let report = run_parent_turn_at_request_budget_with_inputs(
        &fixture,
        Arc::clone(&provider) as Arc<dyn pet_kernel::ports::Provider>,
        turn,
        "submission:wrapup-base",
        "write the parent file",
        verification,
        inputs,
    )
    .await;

    assert_eq!(
        provider.call_count(),
        3,
        "two work requests and one wrap-up"
    );
    assert_eq!(
        std::fs::read_to_string(&parent_file).expect("parent file"),
        "parent ready",
        "the second work request's tool call was never dispatched"
    );
    assert_eq!(report.terminal_state, TerminalState::Completed);
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    assert_eq!(report.reason_codes[0].code, "completed_verified");
    assert_eq!(report.answer, "fresh wrap-up answer");
    let delivery = delivery_event(&fixture);
    assert_eq!(delivery["partial"], false, "{delivery}");
    assert!(pending_of(&delivery).is_empty(), "{delivery}");
    fixture.cleanup();
}

/// A read-only result that lands after the last work request is shown by the wrap-up request:
/// the confirmed consumption clears it from pending, and the next projection stops offering it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn budget_wrap_up_consumes_read_only_result_and_clears_pending() {
    use pet_kernel::event::TerminalState;
    use pet_kernel::Verdict;

    let fixture = close_fixture("wrapup-readonly", None);
    let turn = "turn:wrapup-readonly";
    let parent_file = fixture.workspace.join("report.txt");
    let provider = BudgetChildProvider::new(
        vec![
            ScriptedTurn::tool_use(vec![
                ScriptedToolCall {
                    name: "task.spawn".to_string(),
                    arguments: parent_spawn_tool_call("child reads", "read_only", false),
                    delay_ms: None,
                },
                ScriptedToolCall {
                    name: "fs.write".to_string(),
                    arguments: json!({
                        "path": pet_kernel::paths::display_path(&parent_file),
                        "content": "parent ready",
                    }),
                    delay_ms: None,
                },
            ]),
            ScriptedTurn::tool_use(vec![dummy_parent_call(&parent_file)]),
            ScriptedTurn::text("fresh wrap-up with the read-only result"),
        ],
        Some(second_call_child(&fixture, turn, "child reads").await),
    );
    let inputs = production_async_inputs(&fixture);
    let verification = budget_verification(&parent_file, "parent ready");
    let report = run_parent_turn_at_request_budget_with_inputs(
        &fixture,
        Arc::clone(&provider) as Arc<dyn pet_kernel::ports::Provider>,
        turn,
        "submission:wrapup-readonly",
        "use the read-only child result",
        verification,
        Arc::clone(&inputs),
    )
    .await;

    let rows = fixture.store.task_children(turn).expect("children");
    assert_eq!(rows.len(), 1, "{rows:?}");
    assert_eq!(rows[0].state, "settled", "{rows:?}");
    assert_eq!(rows[0].workspace_mode, "read_only");
    let results = fixture.store.task_results(turn).expect("results");
    assert_eq!(results.len(), 1, "{results:?}");
    let receipt = format!("{}@{}", results[0].task_id, results[0].result_revision);
    assert!(results[0].consumed_at.is_none(), "read-only: {results:?}");
    assert!(results[0].merge_committed_at.is_none(), "{results:?}");

    assert_eq!(provider.call_count(), 3, "no extra ordinary model request");
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    assert_eq!(report.reason_codes[0].code, "completed_verified");
    assert_eq!(report.answer, "fresh wrap-up with the read-only result");
    let delivery = delivery_event(&fixture);
    assert_eq!(delivery["partial"], false, "{delivery}");
    let pending = pending_of(&delivery);
    assert!(
        pending.iter().all(|item| !item.contains(&receipt)),
        "the consumed read-only result is no longer pending: {pending:?}"
    );
    assert!(
        async_consumed_receipts(&fixture.store).contains(&receipt),
        "the wrap-up request confirmed the receipt"
    );
    assert!(
        fixture
            .store
            .task_results_unaccepted(turn)
            .expect("unaccepted")
            .is_empty(),
        "the result is accepted durably"
    );
    let next = inputs.adopted_for_turn(&turn_scope(turn));
    assert!(
        next.is_none(),
        "the next projection does not offer the consumed result again: {next:?}"
    );
    fixture.cleanup();
}

/// A write-capable result shown for the first time by the wrap-up becomes ready to merge; the
/// final check merges it once before the independent verification sees the workspace.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn budget_wrap_up_merges_write_result_after_consumption_before_verification() {
    use pet_kernel::event::TerminalState;
    use pet_kernel::Verdict;

    let fixture = close_fixture("wrapup-write", Some("child.txt"));
    let turn = "turn:wrapup-write";
    let parent_file = fixture.workspace.join("report.txt");
    let merged_file = fixture.workspace.join("child.txt");
    let provider = BudgetChildProvider::new(
        vec![
            ScriptedTurn::tool_use(vec![
                ScriptedToolCall {
                    name: "task.spawn".to_string(),
                    arguments: parent_spawn_tool_call("child writes", "isolated_write", false),
                    delay_ms: None,
                },
                ScriptedToolCall {
                    name: "fs.write".to_string(),
                    arguments: json!({
                        "path": pet_kernel::paths::display_path(&parent_file),
                        "content": "parent ready",
                    }),
                    delay_ms: None,
                },
            ]),
            ScriptedTurn::tool_use(vec![dummy_parent_call(&parent_file)]),
            ScriptedTurn::text("fresh wrap-up with the write result"),
        ],
        Some(second_call_child(&fixture, turn, "child writes").await),
    );
    let inputs = production_async_inputs(&fixture);
    let verification = budget_verification(&merged_file, "written by child writes\n");
    let report = run_parent_turn_at_request_budget_with_inputs(
        &fixture,
        Arc::clone(&provider) as Arc<dyn pet_kernel::ports::Provider>,
        turn,
        "submission:wrapup-write",
        "use the write-capable child result",
        verification,
        Arc::clone(&inputs),
    )
    .await;

    let rows = fixture.store.task_children(turn).expect("children");
    assert_eq!(rows.len(), 1, "{rows:?}");
    assert_eq!(rows[0].state, "settled", "{rows:?}");
    let results = fixture.store.task_results(turn).expect("results");
    assert_eq!(results.len(), 1, "{results:?}");
    let receipt = format!("{}@{}", results[0].task_id, results[0].result_revision);
    assert!(results[0].consumed_at.is_some(), "merged: {results:?}");
    assert!(
        results[0].merge_committed_at.is_some(),
        "merged: {results:?}"
    );

    assert_eq!(provider.call_count(), 3, "no extra ordinary model request");
    assert_eq!(
        std::fs::read_to_string(&merged_file).expect("merged child file"),
        "written by child writes\n",
        "the final ready merge check wrote the child result before verification"
    );
    assert_eq!(
        std::fs::read_to_string(&parent_file).expect("parent file"),
        "parent ready"
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    assert_eq!(report.reason_codes[0].code, "completed_verified");
    let delivery = delivery_event(&fixture);
    assert_eq!(delivery["partial"], false, "{delivery}");
    let pending = pending_of(&delivery);
    assert!(
        pending.iter().all(|item| !item.contains(&receipt)),
        "the merged write result is no longer pending: {pending:?}"
    );
    assert!(
        async_consumed_receipts(&fixture.store).contains(&receipt),
        "the wrap-up request confirmed the receipt"
    );
    assert!(fixture
        .store
        .task_results_unaccepted(turn)
        .expect("unaccepted")
        .is_empty());
    let next = inputs.adopted_for_turn(&turn_scope(turn));
    assert!(
        next.is_none(),
        "the next projection does not offer the merged result again: {next:?}"
    );
    fixture.cleanup();
}

/// A background terminal is not a child task result: the wrap-up consumes its receipt, and
/// nothing claims an unmerged subtask result or makes the verified delivery partial.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn budget_wrap_up_consumes_exec_receipt_without_claiming_unmerged_child() {
    use pet_kernel::event::TerminalState;
    use pet_kernel::Verdict;

    let fixture = close_fixture("wrapup-exec", None);
    let turn = "turn:wrapup-exec";
    let parent_file = fixture.workspace.join("report.txt");
    let identity = identity_for(turn);
    let provider = BudgetChildProvider::with_action(
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({
                    "path": pet_kernel::paths::display_path(&parent_file),
                    "content": "parent ready",
                }),
                delay_ms: None,
            }]),
            ScriptedTurn::tool_use(vec![dummy_parent_call(&parent_file)]),
            ScriptedTurn::text("fresh wrap-up with the exec fact"),
        ],
        Some(SecondCallAction::Exec {
            store: fixture.store.clone(),
            identity,
            task_id: "bg-wrapup".to_string(),
        }),
    );
    let inputs = production_async_inputs(&fixture);
    let verification = budget_verification(&parent_file, "parent ready");
    let report = run_parent_turn_at_request_budget_with_inputs(
        &fixture,
        Arc::clone(&provider) as Arc<dyn pet_kernel::ports::Provider>,
        turn,
        "submission:wrapup-exec",
        "use the background process fact",
        verification,
        Arc::clone(&inputs),
    )
    .await;

    let receipt = "exec:bg-wrapup@1".to_string();
    assert_eq!(provider.call_count(), 3, "no extra ordinary model request");
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    let delivery = delivery_event(&fixture);
    assert_eq!(delivery["partial"], false, "{delivery}");
    let pending = pending_of(&delivery);
    assert!(
        pending
            .iter()
            .all(|item| !item.contains("bg-wrapup") && !item.contains("subtask")),
        "an exec terminal is not named as an unmerged subtask result: {pending:?}"
    );
    assert!(
        async_consumed_receipts(&fixture.store).contains(&receipt),
        "the wrap-up request confirmed the exec receipt"
    );
    assert!(
        !fixture.workspace.join("child.txt").exists(),
        "no child workspace write happened"
    );
    let next = inputs.adopted_for_turn(&turn_scope(turn));
    assert!(
        next.is_none(),
        "the next projection stops offering the consumed exec terminal: {next:?}"
    );
    fixture.cleanup();
}

/// A child reply message is not a child task result either: its receipt is consumed by the
/// wrap-up and it never makes the delivery claim an unmerged subtask result.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn budget_wrap_up_consumes_reply_receipt_without_claiming_unmerged_child() {
    use pet_kernel::event::TerminalState;
    use pet_kernel::Verdict;

    let fixture = close_fixture("wrapup-reply", None);
    let turn = "turn:wrapup-reply";
    let parent_file = fixture.workspace.join("report.txt");
    let identity = identity_for(turn);
    let sender = Identity::new(
        "profile:f3b",
        "instance:f3b",
        1,
        "backend:local-harness",
        "session:parent--child",
        "branch:child",
    );
    let provider = BudgetChildProvider::with_action(
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({
                    "path": pet_kernel::paths::display_path(&parent_file),
                    "content": "parent ready",
                }),
                delay_ms: None,
            }]),
            ScriptedTurn::tool_use(vec![dummy_parent_call(&parent_file)]),
            ScriptedTurn::text("fresh wrap-up with the reply"),
        ],
        Some(SecondCallAction::Reply {
            store: fixture.store.clone(),
            identity,
            sender: Box::new(sender),
            task_id: "task:reply-child".to_string(),
            turn: turn.to_string(),
        }),
    );
    let inputs = production_async_inputs(&fixture);
    let verification = budget_verification(&parent_file, "parent ready");
    let report = run_parent_turn_at_request_budget_with_inputs(
        &fixture,
        Arc::clone(&provider) as Arc<dyn pet_kernel::ports::Provider>,
        turn,
        "submission:wrapup-reply",
        "use the child reply",
        verification,
        Arc::clone(&inputs),
    )
    .await;

    assert_eq!(provider.call_count(), 3, "no extra ordinary model request");
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    let consumed = async_consumed_receipts(&fixture.store);
    let reply_receipt = consumed
        .iter()
        .find(|receipt| receipt.starts_with("reply:"))
        .cloned()
        .expect("the wrap-up confirmed a reply receipt");
    let delivery = delivery_event(&fixture);
    assert_eq!(delivery["partial"], false, "{delivery}");
    let pending = pending_of(&delivery);
    assert!(
        pending
            .iter()
            .all(|item| !item.contains(&reply_receipt) && !item.contains("subtask")),
        "a reply message is not named as an unmerged subtask result: {pending:?}"
    );
    assert!(
        !fixture.workspace.join("child.txt").exists(),
        "no child workspace write happened"
    );
    let next = inputs.adopted_for_turn(&turn_scope(turn));
    assert!(
        next.is_none(),
        "the next projection stops offering the consumed reply: {next:?}"
    );
    fixture.cleanup();
}

/// When the wrap-up fails, the result was never shown and never consumed: the delivery stays
/// pending/partial and the next projection offers the same receipt again.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn budget_wrap_up_failure_keeps_unshown_task_result_pending_for_next_turn() {
    use pet_kernel::event::TerminalState;

    let fixture = close_fixture("wrapup-failed", Some("child.txt"));
    let turn = "turn:wrapup-failed";
    let parent_file = fixture.workspace.join("report.txt");
    let provider = BudgetChildProvider::new(
        vec![
            ScriptedTurn::tool_use(vec![
                ScriptedToolCall {
                    name: "task.spawn".to_string(),
                    arguments: parent_spawn_tool_call("child writes", "isolated_write", false),
                    delay_ms: None,
                },
                ScriptedToolCall {
                    name: "fs.write".to_string(),
                    arguments: json!({
                        "path": pet_kernel::paths::display_path(&parent_file),
                        "content": "parent ready",
                    }),
                    delay_ms: None,
                },
            ]),
            ScriptedTurn::tool_use(vec![dummy_parent_call(&parent_file)]),
            ScriptedTurn::failing("the wrap-up endpoint is down"),
        ],
        Some(second_call_child(&fixture, turn, "child writes").await),
    );
    let inputs = production_async_inputs(&fixture);
    let verification = budget_verification(&parent_file, "parent ready");
    let report = run_parent_turn_at_request_budget_with_inputs(
        &fixture,
        Arc::clone(&provider) as Arc<dyn pet_kernel::ports::Provider>,
        turn,
        "submission:wrapup-failed",
        "keep the child result for the next turn",
        verification,
        Arc::clone(&inputs),
    )
    .await;

    let rows = fixture.store.task_children(turn).expect("children");
    assert_eq!(rows.len(), 1, "{rows:?}");
    let results = fixture.store.task_results(turn).expect("results");
    assert_eq!(results.len(), 1, "{results:?}");
    let receipt = format!("{}@{}", results[0].task_id, results[0].result_revision);
    assert_eq!(
        provider.call_count(),
        3,
        "two work requests and one failed wrap-up"
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert!(
        !fixture.workspace.join("child.txt").exists(),
        "an unshown write result is not merged"
    );
    assert_eq!(
        async_consumed_receipts(&fixture.store),
        Vec::<String>::new(),
        "a failed wrap-up confirms no receipt"
    );
    let delivery = delivery_event(&fixture);
    assert_eq!(delivery["partial"], true, "{delivery}");
    let pending = pending_of(&delivery);
    let child_note = pending
        .iter()
        .find(|item| item.contains(&receipt))
        .unwrap_or_else(|| panic!("the unshown result stays pending: {pending:?}"));
    assert!(
        child_note.contains("not shown"),
        "the pending fact says the result was not shown to the model: {child_note}"
    );
    let next = inputs.adopted_for_turn(&turn_scope(turn));
    let next = next.expect("the next projection still offers the result");
    assert!(
        next.refs.contains(&receipt),
        "the next projection offers the unconsumed receipt again: {:?}",
        next.refs
    );
    fixture.cleanup();
}

/// A write-capable result shown by the wrap-up whose final merge conflicts is named as
/// shown-but-unmerged, not as a result waiting for the next turn's projection.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn budget_wrap_up_records_shown_but_unmerged_write_result_after_merge_conflict() {
    use pet_kernel::event::TerminalState;
    use pet_kernel::Verdict;

    let fixture = close_fixture("wrapup-unmerged", Some("child.txt"));
    let turn = "turn:wrapup-unmerged";
    let parent_owned = fixture.workspace.join("child.txt");
    let provider = BudgetChildProvider::new(
        vec![
            ScriptedTurn::tool_use(vec![
                ScriptedToolCall {
                    name: "task.spawn".to_string(),
                    arguments: parent_spawn_tool_call("child writes", "isolated_write", false),
                    delay_ms: None,
                },
                ScriptedToolCall {
                    name: "fs.write".to_string(),
                    arguments: json!({
                        "path": pet_kernel::paths::display_path(&parent_owned),
                        "content": "parent owns the path",
                    }),
                    delay_ms: None,
                },
            ]),
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({
                    "path": pet_kernel::paths::display_path(&parent_owned),
                    "content": "second work request must not run",
                }),
                delay_ms: None,
            }]),
            ScriptedTurn::text("fresh wrap-up with the conflicting write result"),
        ],
        Some(second_call_child(&fixture, turn, "child writes").await),
    );
    let inputs = production_async_inputs(&fixture);
    let verification = budget_verification(&parent_owned, "parent owns the path");
    let report = run_parent_turn_at_request_budget_with_inputs(
        &fixture,
        Arc::clone(&provider) as Arc<dyn pet_kernel::ports::Provider>,
        turn,
        "submission:wrapup-unmerged",
        "report the conflicting write result honestly",
        verification,
        Arc::clone(&inputs),
    )
    .await;

    let results = fixture.store.task_results(turn).expect("results");
    assert_eq!(results.len(), 1, "{results:?}");
    let receipt = format!("{}@{}", results[0].task_id, results[0].result_revision);
    assert!(
        results[0].merge_committed_at.is_none(),
        "the conflicting merge did not commit: {results:?}"
    );
    assert_eq!(provider.call_count(), 3, "no extra ordinary model request");
    assert_eq!(
        std::fs::read_to_string(&parent_owned).expect("parent file"),
        "parent owns the path",
        "a conflicting merge keeps the parent's bytes"
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    let delivery = delivery_event(&fixture);
    assert_eq!(delivery["partial"], true, "{delivery}");
    let pending = pending_of(&delivery);
    let note = pending
        .iter()
        .find(|item| item.contains(&receipt))
        .unwrap_or_else(|| panic!("the unmerged result is named pending: {pending:?}"));
    assert!(
        note.contains("shown to the model") && note.contains("not been merged"),
        "the pending fact distinguishes shown-but-unmerged from unshown: {note}"
    );
    assert!(
        async_consumed_receipts(&fixture.store).contains(&receipt),
        "the wrap-up request did show and consume the receipt"
    );
    let next = inputs.adopted_for_turn(&turn_scope(turn));
    assert!(
        next.is_none(),
        "the consumed receipt is not offered by the next projection: {next:?}"
    );
    fixture.cleanup();
}

/// A child result source wrapper that releases a held child on the wrap-up assembly, after
/// the budget close has already snapshotted the child as still running.
struct ReleaseBeforeWrapUp {
    inner: Arc<dyn ChildResultSource>,
    gate: Arc<HeldRunner>,
    service: Arc<TaskService>,
    store: Store,
    identity: Identity,
    turn: String,
    instruction: String,
    adoptions: AtomicUsize,
    released: AtomicBool,
    saw_running_at_close: AtomicBool,
}

impl ChildResultSource for ReleaseBeforeWrapUp {
    fn progress_coordinates(&self, scope: &ChildTurnScope) -> Option<String> {
        self.inner.progress_coordinates(scope)
    }

    fn adopted_for_turn(&self, scope: &ChildTurnScope) -> Option<ChildAdoption> {
        self.adoptions.fetch_add(1, Ordering::SeqCst);
        let running_now =
            self.inner.still_running(scope) > 0 || !self.inner.pending_children(scope).is_empty();
        if !self.released.load(Ordering::SeqCst) && running_now {
            self.saw_running_at_close.store(true, Ordering::SeqCst);
        }
        let wrap_up_intent = self
            .store
            .read_all_events(&self.identity.session_id, &self.identity.branch_id)
            .map(|events| {
                events.iter().any(|event| {
                    event.category == pet_kernel::event::Category::UserIntent
                        && event.payload["submissionId"]
                            .as_str()
                            .is_some_and(|id| id.ends_with("-wrap-up"))
                })
            })
            .unwrap_or(false);
        if !self.released.load(Ordering::SeqCst) && wrap_up_intent {
            self.released.store(true, Ordering::SeqCst);
            let gate = Arc::clone(&self.gate);
            let service = Arc::clone(&self.service);
            let store = self.store.clone();
            let turn = self.turn.clone();
            let instruction = self.instruction.clone();
            tokio::task::block_in_place(|| {
                tokio::runtime::Handle::current().block_on(async move {
                    gate.release(&instruction).await;
                    let deadline = Instant::now() + Duration::from_secs(10);
                    loop {
                        // Every child of this turn, not just the first: a wrap-up that runs
                        // while an older sibling is already settled has two rows to check,
                        // and "the first row is settled" would release the page before the
                        // child this wrapper exists for had finished.
                        let settled = store.task_children(&turn).is_ok_and(|rows| {
                            !rows.is_empty()
                                && rows.iter().all(|row| {
                                    row.state == "settled"
                                        && service
                                            .child(&row.task_id)
                                            .is_some_and(|child| child.phase.is_terminal())
                                })
                        }) && store
                            .task_results(&turn)
                            .is_ok_and(|results| !results.is_empty());
                        if settled {
                            break;
                        }
                        assert!(
                            Instant::now() < deadline,
                            "the child released before wrap-up never settled"
                        );
                        tokio::time::sleep(Duration::from_millis(5)).await;
                    }
                });
            });
        }
        self.inner.adopted_for_turn(scope)
    }

    fn accepted(&self, scope: &ChildTurnScope, refs: &[String]) {
        self.inner.accepted(scope, refs)
    }

    fn still_running(&self, scope: &ChildTurnScope) -> u64 {
        self.inner.still_running(scope)
    }

    fn pending_children(&self, scope: &ChildTurnScope) -> Vec<ChildPending> {
        self.inner.pending_children(scope)
    }
}

/// A child that was still running at the budget close, then finished and was consumed by
/// the wrap-up before assembly: the post-wrap-up recheck must clear the stale running,
/// unconfirmed and readiness facts, merge the result, and deliver a complete verified turn.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn budget_wrap_up_recheck_clears_child_that_finished_before_assembly() {
    use pet_kernel::event::TerminalState;
    use pet_kernel::Verdict;

    let fixture = close_fixture("wrapup-running-recheck", Some("child.txt"));
    let turn = "turn:wrapup-running-recheck";
    let parent_file = fixture.workspace.join("report.txt");
    let merged_file = fixture.workspace.join("child.txt");
    let provider = BudgetChildProvider::new(
        vec![
            ScriptedTurn::tool_use(vec![
                ScriptedToolCall {
                    name: "task.spawn".to_string(),
                    arguments: parent_spawn_tool_call("child writes", "isolated_write", false),
                    delay_ms: None,
                },
                ScriptedToolCall {
                    name: "fs.write".to_string(),
                    arguments: json!({
                        "path": pet_kernel::paths::display_path(&parent_file),
                        "content": "parent ready",
                    }),
                    delay_ms: None,
                },
            ]),
            ScriptedTurn::tool_use(vec![dummy_parent_call(&parent_file)]),
            ScriptedTurn::text("fresh wrap-up after the child finished"),
        ],
        None,
    );
    let inputs = production_async_inputs(&fixture);
    let source = Arc::new(ReleaseBeforeWrapUp {
        inner: inputs.child_results(),
        gate: Arc::clone(&fixture.gate),
        service: Arc::clone(&fixture.service),
        store: fixture.store.clone(),
        identity: identity_for(turn),
        turn: turn.to_string(),
        instruction: "child writes".to_string(),
        adoptions: AtomicUsize::new(0),
        released: AtomicBool::new(false),
        saw_running_at_close: AtomicBool::new(false),
    });
    let verification = budget_verification(&merged_file, "written by child writes\n");
    let bind_source = Arc::clone(&source) as Arc<dyn ChildResultSource>;
    let report = run_parent_turn_at_request_budget_with_bind(
        &fixture,
        Arc::clone(&provider) as Arc<dyn pet_kernel::ports::Provider>,
        turn,
        "submission:wrapup-running-recheck",
        "use the child that finishes before the wrap-up",
        verification,
        move |runner| {
            runner
                .with_child_results(bind_source)
                .with_async_inputs(inputs.async_inputs())
        },
    )
    .await;

    assert!(
        source.saw_running_at_close.load(Ordering::SeqCst),
        "the child was still running when the budget close snapshotted the join state"
    );
    assert!(
        source.adoptions.load(Ordering::SeqCst) >= 3,
        "the wrap-up assembly and the post-wrap-up recheck both read the child facts"
    );
    let rows = fixture.store.task_children(turn).expect("children");
    assert_eq!(rows.len(), 1, "{rows:?}");
    assert_eq!(rows[0].state, "settled", "{rows:?}");
    let results = fixture.store.task_results(turn).expect("results");
    assert_eq!(results.len(), 1, "{results:?}");
    let receipt = format!("{}@{}", results[0].task_id, results[0].result_revision);
    assert!(
        results[0].consumed_at.is_some() && results[0].merge_committed_at.is_some(),
        "the wrap-up consumed and merged the result: {results:?}"
    );
    assert_eq!(
        std::fs::read_to_string(&merged_file).expect("merged child file"),
        "written by child writes\n"
    );
    assert_eq!(provider.call_count(), 3, "no extra ordinary model request");
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    assert_eq!(report.reason_codes[0].code, "completed_verified");
    assert_eq!(report.answer, "fresh wrap-up after the child finished");
    assert!(
        async_consumed_receipts(&fixture.store).contains(&receipt),
        "the wrap-up request confirmed the result receipt"
    );
    let delivery = delivery_event(&fixture);
    assert_eq!(delivery["partial"], false, "{delivery}");
    let pending = pending_of(&delivery);
    assert!(
        pending.is_empty(),
        "no stale running, readiness or unshown fact survives the recheck: {pending:?}"
    );
    fixture.cleanup();
}

/// A@1 adopted, then resumed to A@2 and adopted: the budget close merges only the current
/// generation. The superseded A@1 is history rather than a pending merge, so the verified
/// delivery is complete.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn budget_merge_uses_current_generation_and_does_not_keep_superseded_pending() {
    use pet_kernel::event::TerminalState;
    use pet_kernel::Verdict;

    let fixture = close_fixture("budget-resume-current-gen", Some("child.txt"));
    let turn = "turn:budget-resume-current-gen";
    let parent_file = fixture.workspace.join("report.txt");
    let merged_file = fixture.workspace.join("child.txt");
    let parent = ParentScope::turn(turn, "session:parent", fixture.workspace.clone(), 32);
    let receipt = fixture
        .service
        .spawn(&parent, request("first run", false))
        .await
        .expect("spawn");
    fixture.gate.release("first run").await;
    wait_row_state(&fixture.store, turn, &receipt.task_id, "settled").await;
    wait_child_terminal(&fixture.service, &receipt.task_id).await;

    let provider = BudgetChildProvider::with_resume_on_first(
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({
                    "path": pet_kernel::paths::display_path(&parent_file),
                    "content": "parent ready",
                }),
                delay_ms: None,
            }]),
            ScriptedTurn::text("parent used the latest child revision"),
        ],
        SecondCallAction::Resume {
            service: Arc::clone(&fixture.service),
            gate: Arc::clone(&fixture.gate),
            store: fixture.store.clone(),
            turn: turn.to_string(),
            instruction: "second run".to_string(),
        },
    );
    let inputs = production_async_inputs(&fixture);
    let verification = budget_verification(&merged_file, "written by second run\n");
    let report = run_parent_turn_at_request_budget_with_inputs(
        &fixture,
        Arc::clone(&provider) as Arc<dyn pet_kernel::ports::Provider>,
        turn,
        "submission:budget-resume-current-gen",
        "merge only the current child generation",
        verification,
        Arc::clone(&inputs),
    )
    .await;

    let results = fixture.store.task_results(turn).expect("results");
    assert_eq!(results.len(), 2, "{results:?}");
    let first = results
        .iter()
        .find(|row| row.result_revision == 1)
        .expect("A@1 result row");
    let current = results
        .iter()
        .find(|row| row.result_revision == 2)
        .expect("A@2 result row");
    let superseded_receipt = format!("{}@{}", first.task_id, first.result_revision);
    let current_receipt = format!("{}@{}", current.task_id, current.result_revision);
    assert!(
        first.merge_committed_at.is_none(),
        "the superseded A@1 revision is never merged: {first:?}"
    );
    assert!(
        current.merge_committed_at.is_some(),
        "the current A@2 generation is merged: {current:?}"
    );
    assert_eq!(
        results
            .iter()
            .filter(|row| row.merge_committed_at.is_some())
            .count(),
        1,
        "one merge credential, on the current generation only: {results:?}"
    );
    assert_eq!(
        std::fs::read_to_string(&merged_file).expect("merged child file"),
        "written by second run\n"
    );
    assert_eq!(provider.call_count(), 2, "no extra ordinary model request");
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    assert_eq!(report.reason_codes[0].code, "completed_verified");
    let consumed = async_consumed_receipts(&fixture.store);
    assert!(
        consumed.contains(&current_receipt),
        "the current generation was adopted: {consumed:?}"
    );
    let delivery = delivery_event(&fixture);
    assert_eq!(delivery["partial"], false, "{delivery}");
    let pending = pending_of(&delivery);
    assert!(
        pending
            .iter()
            .all(|item| !item.contains(&superseded_receipt)),
        "the superseded A@1 is not listed as pending: {pending:?}"
    );
    assert!(
        pending.iter().all(|item| !item.contains(&current_receipt)),
        "the merged A@2 is not listed as pending: {pending:?}"
    );
    let next = inputs.adopted_for_turn(&turn_scope(turn));
    assert!(next.is_none(), "nothing remains offered: {next:?}");
    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// ④ the delivery reads the durable rows, not only the source's page
// ---------------------------------------------------------------------------

/// A child-result source whose first `reads` adoption pages predate a settlement they can
/// already be asked about.
///
/// A page is assembled once per request and the closing wait probes the page it has; a result
/// that becomes visible after that assembly is invisible to both. This wrapper reproduces the
/// window without a sleep: the first `reads` answers are `None`, every later call delegates,
/// which is exactly "the next request rebuilds the page".
struct StaleAdoptionSource {
    inner: Arc<dyn ChildResultSource>,
    reads: AtomicUsize,
}

impl StaleAdoptionSource {
    fn new(inner: Arc<dyn ChildResultSource>, stale_reads: usize) -> Arc<StaleAdoptionSource> {
        Arc::new(StaleAdoptionSource {
            inner,
            reads: AtomicUsize::new(stale_reads),
        })
    }
}

impl ChildResultSource for StaleAdoptionSource {
    fn progress_coordinates(&self, scope: &ChildTurnScope) -> Option<String> {
        self.inner.progress_coordinates(scope)
    }

    fn adopted_for_turn(&self, scope: &ChildTurnScope) -> Option<ChildAdoption> {
        let fresh = self
            .reads
            .fetch_update(Ordering::SeqCst, Ordering::SeqCst, |reads| {
                reads.checked_sub(1)
            })
            .is_err();
        if fresh {
            self.inner.adopted_for_turn(scope)
        } else {
            None
        }
    }

    fn accepted(&self, scope: &ChildTurnScope, refs: &[String]) {
        self.inner.accepted(scope, refs)
    }

    fn still_running(&self, scope: &ChildTurnScope) -> u64 {
        self.inner.still_running(scope)
    }

    fn pending_children(&self, scope: &ChildTurnScope) -> Vec<ChildPending> {
        self.inner.pending_children(scope)
    }
}

/// A settled write-capable result the closing wait's page predates is still owed an adoption:
/// the delivery spends one ordinary round on it instead of handing over an answer that never
/// saw the child, and the merge then lands under that answer.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ordinary_stop_adopts_a_write_result_its_closing_page_predates() {
    use pet_kernel::event::TerminalState;
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};

    let fixture = close_fixture("ordinary-stale-write", Some("child.txt"));
    let turn = "turn:ordinary-stale-write";
    let merged = fixture.workspace.join("child.txt");
    let parent = ParentScope::turn(turn, "session:parent", fixture.workspace.clone(), 32);
    let receipt = fixture
        .service
        .spawn(&parent, request("child writes", false))
        .await
        .expect("spawn");
    fixture.gate.release("child writes").await;
    wait_row_state(&fixture.store, turn, &receipt.task_id, "settled").await;
    wait_child_terminal(&fixture.service, &receipt.task_id).await;

    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("answer that predates the child"),
        ScriptedTurn::text("answer that saw the child"),
    ])));
    // The turn's first page and the closing wait's probe of it: both predate the settlement.
    let source: Arc<dyn ChildResultSource> =
        StaleAdoptionSource::new(Arc::new(StoreChildResults::new(fixture.store.clone())), 2);
    let report = run_parent_turn_with_source(
        &fixture,
        Arc::clone(&provider),
        turn,
        "submission:ordinary-stale-write",
        "deliver the child's work",
        None,
        None,
        None,
        source,
    )
    .await;

    assert_eq!(
        provider.requests().len(),
        2,
        "the delivery spends one round on adoption"
    );
    let second = &provider.requests()[1];
    assert!(
        second.messages.iter().any(|message| message
            .text
            .contains("child finished after it was released")),
        "the adopting request carried the result block"
    );
    assert_eq!(
        std::fs::read_to_string(&merged).expect("merged child file"),
        "written by child writes\n",
        "the adopted result is merged under the answer that saw it"
    );
    let results = fixture.store.task_results(turn).expect("results");
    let row = results
        .iter()
        .find(|row| row.task_id == receipt.task_id)
        .expect("result row");
    assert!(
        row.consumed_at.is_some() && row.merge_committed_at.is_some(),
        "the result is consumed and merged: {row:?}"
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "answer that saw the child");
    let delivery = delivery_event(&fixture);
    let pending = pending_of(&delivery);
    assert!(
        pending.iter().all(|item| !item.contains(&receipt.task_id)),
        "the adopted child is not named pending: {pending:?}"
    );
    fixture.cleanup();
}

/// The same window with a read-only result: nothing is merged, and the durable row is still
/// what makes the delivery spend a round on the adoption instead of claiming the old answer
/// was complete.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn ordinary_stop_adopts_a_read_only_result_its_closing_page_predates() {
    use pet_kernel::event::TerminalState;
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};

    let fixture = close_fixture("ordinary-stale-read", None);
    let turn = "turn:ordinary-stale-read";
    let parent = ParentScope::turn(turn, "session:parent", fixture.workspace.clone(), 32);
    let receipt = fixture
        .service
        .spawn(&parent, read_only_request("child reads"))
        .await
        .expect("spawn");
    fixture.gate.release("child reads").await;
    wait_row_state(&fixture.store, turn, &receipt.task_id, "settled").await;
    wait_child_terminal(&fixture.service, &receipt.task_id).await;

    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("answer that predates the read-only child"),
        ScriptedTurn::text("answer that saw the read-only child"),
    ])));
    let source: Arc<dyn ChildResultSource> =
        StaleAdoptionSource::new(Arc::new(StoreChildResults::new(fixture.store.clone())), 2);
    let report = run_parent_turn_with_source(
        &fixture,
        Arc::clone(&provider),
        turn,
        "submission:ordinary-stale-read",
        "use the read-only result",
        None,
        None,
        None,
        source,
    )
    .await;

    assert_eq!(provider.requests().len(), 2, "one adoption round");
    assert!(
        provider.requests()[1].messages.iter().any(|message| message
            .text
            .contains("child finished after it was released")),
        "the adopting request carried the result block"
    );
    let results = fixture.store.task_results(turn).expect("results");
    let receipt_ref = format!("{}@{}", results[0].task_id, results[0].result_revision);
    assert!(
        async_consumed_receipts(&fixture.store).contains(&receipt_ref),
        "the adopting request confirmed the receipt"
    );
    assert!(results[0].merge_committed_at.is_none(), "{results:?}");
    assert!(
        !fixture.workspace.join("child.txt").exists(),
        "a read-only result writes nothing"
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "answer that saw the read-only child");
    let delivery = delivery_event(&fixture);
    let pending = pending_of(&delivery);
    assert!(
        pending.iter().all(|item| !item.contains(&receipt.task_id)),
        "the adopted read-only result is not named pending: {pending:?}"
    );
    fixture.cleanup();
}

/// A settled write-capable result that cannot buy an adoption round is named pending instead
/// of being delivered as "nothing to merge": the ceiling is spent, so the old answer is the
/// draft the user reads and the result it never saw is named as still open.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_spent_ceiling_names_the_unadopted_result_pending_instead_of_merging_it() {
    use pet_kernel::event::TerminalState;
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};

    let fixture = close_fixture("ordinary-stale-no-budget", Some("child.txt"));
    let turn = "turn:ordinary-stale-no-budget";
    let parent = ParentScope::turn(turn, "session:parent", fixture.workspace.clone(), 32);
    let receipt = fixture
        .service
        .spawn(&parent, request("child writes", false))
        .await
        .expect("spawn");
    fixture.gate.release("child writes").await;
    wait_row_state(&fixture.store, turn, &receipt.task_id, "settled").await;
    wait_child_terminal(&fixture.service, &receipt.task_id).await;

    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("the only answer, written before the child"),
    ])));
    let source: Arc<dyn ChildResultSource> =
        StaleAdoptionSource::new(Arc::new(StoreChildResults::new(fixture.store.clone())), 2);
    let report = run_parent_turn_with_source(
        &fixture,
        Arc::clone(&provider),
        turn,
        "submission:ordinary-stale-no-budget",
        "deliver without room to adopt",
        None,
        None,
        Some(1),
        source,
    )
    .await;

    let results = fixture.store.task_results(turn).expect("results");
    let receipt_ref = format!("{}@{}", results[0].task_id, results[0].result_revision);
    assert_eq!(
        provider.requests().len(),
        1,
        "no second request was made: the ceiling is spent"
    );
    assert!(
        results[0].merge_committed_at.is_none(),
        "an unadopted result is never merged under an answer that never saw it: {results:?}"
    );
    assert!(
        !fixture.workspace.join("child.txt").exists(),
        "nothing was merged"
    );
    let delivery = delivery_event(&fixture);
    assert_eq!(
        delivery["partial"], true,
        "the answer is a draft while the child result is unshown: {delivery}"
    );
    let pending = pending_of(&delivery);
    let note = pending
        .iter()
        .find(|item| item.contains(&receipt_ref))
        .unwrap_or_else(|| panic!("the unshown result is named pending: {pending:?}"));
    assert!(
        note.contains("not shown"),
        "the pending fact says the result was not shown to the model: {note}"
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::BudgetExhausted,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "the only answer, written before the child");
    fixture.cleanup();
}

/// A write result adopted before the budget stop and a read-only one settled under the
/// wrap-up: the final merge is owed to the **older** result too, and it is merged before the
/// independent verification judges the tree.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn budget_wrap_up_merges_an_older_adopted_result_behind_a_read_only_one() {
    use pet_kernel::event::TerminalState;
    use pet_kernel::Verdict;

    let fixture = close_fixture("wrapup-merge-older", Some("child.txt"));
    let turn = "turn:wrapup-merge-older";
    let merged_file = fixture.workspace.join("child.txt");
    let dummy_file = fixture.workspace.join("dummy.txt");
    // The write child is adopted by the turn's first answered request; it is owed a merge
    // from that moment, long before the wrap-up exists.
    let parent = ParentScope::turn(turn, "session:parent", fixture.workspace.clone(), 32);
    let older = fixture
        .service
        .spawn(&parent, request("child a", false))
        .await
        .expect("spawn");
    fixture.gate.release("child a").await;
    wait_row_state(&fixture.store, turn, &older.task_id, "settled").await;
    wait_child_terminal(&fixture.service, &older.task_id).await;

    let provider = BudgetChildProvider::new(
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "task.spawn".to_string(),
                arguments: parent_spawn_tool_call("child b", "read_only", false),
                delay_ms: None,
            }]),
            ScriptedTurn::tool_use(vec![dummy_parent_call(&dummy_file)]),
            ScriptedTurn::text("fresh wrap-up with the read-only result"),
        ],
        None,
    );
    let inputs = production_async_inputs(&fixture);
    // The read-only child settles while the wrap-up's page is assembled, so only it is adopted
    // by that request; the older write result is still owed a merge.
    let source: Arc<dyn ChildResultSource> = Arc::new(ReleaseBeforeWrapUp {
        inner: inputs.child_results(),
        gate: Arc::clone(&fixture.gate),
        service: Arc::clone(&fixture.service),
        store: fixture.store.clone(),
        identity: identity_for(turn),
        turn: turn.to_string(),
        instruction: "child b".to_string(),
        adoptions: AtomicUsize::new(0),
        released: AtomicBool::new(false),
        saw_running_at_close: AtomicBool::new(false),
    });
    let verification = budget_verification(&merged_file, "written by child a\n");
    let report = run_parent_turn_at_request_budget_with_bind(
        &fixture,
        Arc::clone(&provider) as Arc<dyn pet_kernel::ports::Provider>,
        turn,
        "submission:wrapup-merge-older",
        "merge the older adopted result and use the read-only one",
        verification,
        move |runner| {
            runner
                .with_child_results(source)
                .with_async_inputs(inputs.async_inputs())
        },
    )
    .await;

    let rows = fixture.store.task_children(turn).expect("children");
    assert_eq!(rows.len(), 2, "{rows:?}");
    let reader = rows
        .iter()
        .find(|row| row.workspace_mode == "read_only")
        .expect("the read-only child");
    assert_eq!(reader.state, "settled", "{reader:?}");
    let results = fixture.store.task_results(turn).expect("results");
    let older_row = results
        .iter()
        .find(|row| row.task_id == older.task_id)
        .expect("the older result");
    let reader_row = results
        .iter()
        .find(|row| row.task_id == reader.task_id)
        .expect("the read-only result");
    let older_receipt = format!("{}@{}", older_row.task_id, older_row.result_revision);
    let reader_receipt = format!("{}@{}", reader_row.task_id, reader_row.result_revision);
    assert!(
        older_row.merge_committed_at.is_some(),
        "the older adopted result is merged: {older_row:?}"
    );
    assert!(
        reader_row.merge_committed_at.is_none(),
        "a read-only result is never a merge input: {reader_row:?}"
    );
    let merged = async_consumed_receipts(&fixture.store);
    assert!(merged.contains(&older_receipt), "{merged:?}");
    assert!(merged.contains(&reader_receipt), "{merged:?}");
    assert_eq!(
        std::fs::read_to_string(&merged_file).expect("merged child file"),
        "written by child a\n",
        "the merge ran for the obligation the wrap-up did not adopt"
    );
    assert_eq!(provider.call_count(), 3, "no extra ordinary model request");
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    assert_eq!(report.reason_codes[0].code, "completed_verified");
    let delivery = delivery_event(&fixture);
    assert_eq!(delivery["partial"], false, "{delivery}");
    assert!(pending_of(&delivery).is_empty(), "{delivery}");
    fixture.cleanup();
}

/// A read-only result adopted under the wrap-up leaves nothing to merge, and the delivery
/// still owes its seal: the parent's resume entry is closed behind the snapshot the
/// verification judges, so no new child run can be admitted after the answer was written.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn budget_wrap_up_read_only_result_seals_the_delivery() {
    use pet_kernel::event::TerminalState;
    use pet_kernel::Verdict;

    let fixture = close_fixture("wrapup-readonly-seal", None);
    let turn = "turn:wrapup-readonly-seal";
    let parent_file = fixture.workspace.join("report.txt");
    let provider = BudgetChildProvider::new(
        vec![
            ScriptedTurn::tool_use(vec![
                ScriptedToolCall {
                    name: "task.spawn".to_string(),
                    arguments: parent_spawn_tool_call("child reads", "read_only", false),
                    delay_ms: None,
                },
                ScriptedToolCall {
                    name: "fs.write".to_string(),
                    arguments: json!({
                        "path": pet_kernel::paths::display_path(&parent_file),
                        "content": "parent ready",
                    }),
                    delay_ms: None,
                },
            ]),
            ScriptedTurn::tool_use(vec![dummy_parent_call(&parent_file)]),
            ScriptedTurn::text("fresh wrap-up with the read-only result"),
        ],
        Some(second_call_child(&fixture, turn, "child reads").await),
    );
    let inputs = production_async_inputs(&fixture);
    let verification = budget_verification(&parent_file, "parent ready");
    let report = run_parent_turn_at_request_budget_with_inputs(
        &fixture,
        Arc::clone(&provider) as Arc<dyn pet_kernel::ports::Provider>,
        turn,
        "submission:wrapup-readonly-seal",
        "use the read-only child result",
        verification,
        Arc::clone(&inputs),
    )
    .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    let rows = fixture.store.task_children(turn).expect("children");
    assert_eq!(rows.len(), 1, "{rows:?}");
    assert_eq!(rows[0].workspace_mode, "read_only");
    let refused = fixture
        .service
        .resume_child(
            turn,
            "session:parent",
            &rows[0].task_id,
            "a run after delivery",
        )
        .await
        .expect_err("the delivery snapshot closed resume entry");
    match refused {
        TaskError::NotResumable { reason, .. } => assert!(
            reason.contains("delivery"),
            "the refusal names the delivery snapshot: {reason}"
        ),
        other => panic!("expected a not-resumable refusal, got {other:?}"),
    }
    fixture.cleanup();
}

/// A budget close that merges an adopted result and a post-wrap-up recheck that asks again
/// execute the merge once: the proposal digest is attempted once, so the tree, the result
/// claims and the merge history all carry a single merge.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_repeated_delivery_merge_is_executed_once() {
    use pet_kernel::event::TerminalState;
    use pet_kernel::Verdict;

    let fixture = close_fixture("wrapup-merge-idempotent", Some("child.txt"));
    let turn = "turn:wrapup-merge-idempotent";
    let parent_file = fixture.workspace.join("report.txt");
    let merged_file = fixture.workspace.join("child.txt");
    let parent = ParentScope::turn(turn, "session:parent", fixture.workspace.clone(), 32);
    let adopted = fixture
        .service
        .spawn(&parent, request("child writes", false))
        .await
        .expect("spawn");
    fixture.gate.release("child writes").await;
    wait_row_state(&fixture.store, turn, &adopted.task_id, "settled").await;
    wait_child_terminal(&fixture.service, &adopted.task_id).await;

    let provider = BudgetChildProvider::new(
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.write".to_string(),
                arguments: json!({
                    "path": pet_kernel::paths::display_path(&parent_file),
                    "content": "parent ready",
                }),
                delay_ms: None,
            }]),
            ScriptedTurn::tool_use(vec![dummy_parent_call(&parent_file)]),
            ScriptedTurn::text("fresh wrap-up with nothing left to adopt"),
        ],
        None,
    );
    let inputs = production_async_inputs(&fixture);
    let verification = budget_verification(&merged_file, "written by child writes\n");
    let report = run_parent_turn_at_request_budget_with_inputs(
        &fixture,
        Arc::clone(&provider) as Arc<dyn pet_kernel::ports::Provider>,
        turn,
        "submission:wrapup-merge-idempotent",
        "merge the adopted result exactly once",
        verification,
        Arc::clone(&inputs),
    )
    .await;

    let merged_events: Vec<_> = fixture
        .service
        .events(turn)
        .into_iter()
        .filter(|event| event.kind.as_str() == "task_merged" && event.task_id == adopted.task_id)
        .collect();
    assert_eq!(
        merged_events.len(),
        1,
        "one merge line per child, however often the delivery asks: {merged_events:?}"
    );
    assert_eq!(
        report.tool_executions, 2,
        "one fs.write and one task.merge were dispatched: {report:?}"
    );
    let results = fixture.store.task_results(turn).expect("results");
    assert_eq!(
        results
            .iter()
            .filter(|row| row.merge_committed_at.is_some())
            .count(),
        1,
        "{results:?}"
    );
    assert_eq!(
        std::fs::read_to_string(&merged_file).expect("merged child file"),
        "written by child writes\n"
    );
    assert_eq!(provider.call_count(), 3, "no extra ordinary model request");
    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    let delivery = delivery_event(&fixture);
    assert_eq!(delivery["partial"], false, "{delivery}");
    assert!(pending_of(&delivery).is_empty(), "{delivery}");
    fixture.cleanup();
}
