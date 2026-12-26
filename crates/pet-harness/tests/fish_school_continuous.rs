//! F3B Task C1：detach 与父正常回合非阻塞（设计 §14.1、计划 C1）。
//!
//! 这一份钉四件事，全部用**可观察事件**判定，不靠"等一段时间看它变没变"：
//!
//! 1. **detach 的 child 不拖父回合**：父正常回合在 child 还 `running` 时就收口；同一个 child
//!    的 hold 释放发生在父收口**之后**（事件顺序，不是墙钟阈值）。非 detach 的 child 依旧被
//!    计进"父还要等"的那个数（`ChildResultSource::still_running`），旧等待据此不变。
//! 2. **父结束不提前回收池/状态**：`end_turn` 保住池与状态（`kept`、`released == 0`），
//!    detached child 之后还真的能继续花它那一份，收口时才结算。
//! 3. **后台仍受 cap/预算/角色目录约束**：detached 不绕过 `maxChildren`、不绕过池。
//! 4. **Stop 与正常结束是两种动作**：用户 Stop 走 `cancel_parent`，detached 一起停；
//!    单停只停那一个；重启把 running 的 detached 行标成 `unknown` 且绝不重跑。
//!
//! 另外两条边界也在这里：鱼群关着时 `detach` 被拒（授权来自用户开启鱼群），以及
//! `detached` 是**durable** 的（行上那一列就是授权记录，父结束时不靠再读一遍配置）。

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_harness::config_service::{ConfigService, LiveState, PatchReply, PatchRequest};
use pet_harness::tasks::{
    ChildPhase, ChildPlan, ChildRunContext, ChildRunOutcome, ChildRunner, ChildSpawnFacts,
    ParentScope, ResultKind, SpawnRequest, TaskBudget, TaskConfig, TaskError, TaskEventKind,
    TaskService, VerificationState, WorkspaceMode,
};
use pet_kernel::ports::BoxFut;
use pet_kernel::CancelToken;
use pet_store::{Store, StoreOptions, TaskChildRow};

// ---------------------------------------------------------------------------
// fixture
// ---------------------------------------------------------------------------

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-f3b-c1-{label}-{}-{}",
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

/// The committed connections document: fish school on, one ready `executor`.
fn connections_document(enabled: bool) -> Value {
    json!({
        "connections": [
            {
                "connectionId": "conn:main",
                "label": "主连接",
                "protocol": "openai_chat",
                "baseUrl": "http://127.0.0.1:9/v1",
                "credentialRef": "provider/main",
                "models": [{"id": "main-model", "facts": {
                    "contextWindow": {"value": 131072, "source": "user"},
                    "maxOutputTokens": {"value": 8192, "source": "user"},
                    "toolCalling": {"state": "supported", "source": "user"}
                }}],
            },
            {
                "connectionId": "conn:work",
                "label": "力工连接",
                "protocol": "openai_chat",
                "baseUrl": "http://127.0.0.1:9/v1",
                "credentialRef": "provider/work",
                "models": [{"id": "work-model", "facts": {
                    "contextWindow": {"value": 32768, "source": "user"},
                    "maxOutputTokens": {"value": 4096, "source": "user"},
                    "toolCalling": {"state": "supported", "source": "user"}
                }}],
            }
        ],
        "fishSchool": {
            "enabled": enabled,
            "roles": [{
                "roleId": "executor",
                "name": "力工肥鱼",
                "kind": "executor",
                "modelRef": {"connectionId": "conn:work", "modelId": "work-model"},
                "enabled": true,
                "instructions": "",
            }],
        },
    })
}

fn seed_connections(store: &Store, document: Value) -> u64 {
    for connection in ["conn:main", "conn:work"] {
        std::env::set_var(
            pet_harness::provider_factory::credential_env_name(connection),
            "test-key-for-a-role",
        );
    }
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
                mutation_id: format!("mutation:f3b-{}", pet_kernel::time::now_epoch_millis()),
            },
            &LiveState::idle(),
        )
        .expect("patch runs")
    {
        PatchReply::Committed(committed) => committed.revision,
        PatchReply::Conflict(_) => panic!("the seed patch conflicted"),
    }
}

/// A child runner that **holds** until the test releases it, and records what it ran.
///
/// The hold is the point: "the parent did not wait" is only observable while the child is still
/// inside its run, so the child must be provably still there when the parent returns.
struct HeldRunner {
    started: Arc<Mutex<Vec<String>>>,
    waiting: Arc<Mutex<std::collections::HashMap<String, tokio::sync::oneshot::Sender<()>>>>,
    released: Arc<Mutex<Vec<Instant>>>,
    runs: Arc<AtomicUsize>,
    /// When set, a released `isolated_write` child writes this workspace-relative file in its
    /// own snapshot and reports it as a changed path, so a parent merge can be observed on disk.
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
            runs: Arc::new(AtomicUsize::new(0)),
            write,
        })
    }

    fn started_count(&self) -> usize {
        self.started.lock().expect("started").len()
    }

    fn runs(&self) -> usize {
        self.runs.load(Ordering::SeqCst)
    }

    fn released(&self) -> Vec<Instant> {
        self.released.lock().expect("released").clone()
    }

    /// Lets the child whose instruction is `instruction` finish. Waits for it to have started
    /// first (a start is asynchronous), so "it never started" is a test bug, not a flake.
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
    runs: Arc<AtomicUsize>,
    write: Option<String>,
}

impl ChildPlan for HeldPlan {
    fn identity(&self) -> Option<pet_harness::tasks::ChildIdentity> {
        Some(pet_harness::tasks::ChildIdentity {
            provider: "openai-compatible:conn:work".to_string(),
            model_id: "work-model".to_string(),
            connection_id: Some("conn:work".to_string()),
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
            self.runs.fetch_add(1, Ordering::SeqCst);
            self.waiting
                .lock()
                .expect("waiting")
                .insert(ctx.instruction.clone(), tx);
            // A stop must really end this child, so the hold yields to the cancel token: a
            // fixture that ignored it would make "the stop settled it" untestable.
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
            runs: Arc::clone(&self.runs),
            write: self.write.clone(),
        })))
    }

    fn run(&self, ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        // Every fixture here goes through `pin`; this fallback keeps the trait honest without
        // inventing a plan the service never asked for.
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

fn service_with(
    root: &Path,
    store: &Store,
    cap: usize,
    _pool: u64,
) -> (Arc<TaskService>, Arc<HeldRunner>) {
    let runner = HeldRunner::new();
    let as_runner: Arc<dyn ChildRunner> = Arc::clone(&runner) as Arc<dyn ChildRunner>;
    let service = TaskService::new(TaskConfig::new(cap), as_runner, root.join("tasks"))
        .with_store(store.clone());
    (service, runner)
}

fn request(task: &str, detach: bool, role: Option<&str>) -> SpawnRequest {
    SpawnRequest {
        task: task.to_string(),
        workspace_mode: if role == Some("executor") {
            WorkspaceMode::IsolatedWrite
        } else {
            WorkspaceMode::ReadOnly
        },
        allowed_paths: Vec::new(),
        budget: TaskBudget::requests(2),
        deadline_ms: None,
        role_id: role.map(str::to_string),
        detach,
        origin: Default::default(),
    }
}

/// Waits for the fixture runner to have entered `want` runs, by observing the runner itself
/// (the child's phase is set before its run future is polled, so a phase is not a start).
async fn wait_started(gate: &HeldRunner, want: usize) {
    let deadline = Instant::now() + Duration::from_secs(10);
    while gate.started_count() < want {
        assert!(
            Instant::now() < deadline,
            "only {} child(ren) started, wanted {want}",
            gate.started_count()
        );
        tokio::time::sleep(Duration::from_millis(2)).await;
    }
}

/// Waits for a phase by observing the service's own state (bounded, no fixed delay the
/// assertion depends on).
async fn wait_phase(tasks: &Arc<TaskService>, task_id: &str, want: ChildPhase) {
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        if let Some(child) = tasks.child(task_id) {
            if child.phase == want {
                return;
            }
        }
        assert!(
            Instant::now() < deadline,
            "task {task_id} never reached {:?}: {:?}",
            want,
            tasks.child(task_id).map(|child| child.phase)
        );
        tokio::time::sleep(Duration::from_millis(2)).await;
    }
}

/// Waits for a child's **durable** state, which outlives the parent's in-memory turn state
/// (that state is reclaimed as soon as its last child settles — which is the point of C1).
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

fn durable_row(store: &Store, turn: &str, task_id: &str) -> TaskChildRow {
    store
        .task_children(turn)
        .expect("children read")
        .into_iter()
        .find(|row| row.task_id == task_id)
        .expect("the child's durable row")
}

// ---------------------------------------------------------------------------
// ① durable 标记：它就是授权记录，也是父结束时不等待的那个过滤条件
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn detach_is_a_durable_flag_on_the_child_row() {
    let root = temp_root("flag");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, gate) = service_with(&root, &store, 2, 32);
    let parent = ParentScope::turn("turn:flag", "session:parent", root.join("workspace"), 32);
    let plain = service
        .spawn(&parent, request("普通一胎", false, Some("executor")))
        .await
        .expect("spawn");
    let detached = service
        .spawn(&parent, request("后台一胎", true, Some("executor")))
        .await
        .expect("spawn");

    assert!(
        !durable_row(&store, "turn:flag", &plain.task_id).detached,
        "a plain spawn must not be marked detached"
    );
    assert!(
        durable_row(&store, "turn:flag", &detached.task_id).detached,
        "the marker has to survive on the row: it is the authorization record the parent's \
         finish is judged on"
    );
    // 这一条同时说明 cap 没有因为 detach 被绕过：两胎都真的要起来了。
    wait_phase(&service, &plain.task_id, ChildPhase::Running).await;
    wait_phase(&service, &detached.task_id, ChildPhase::Running).await;
    // A phase is published before the plan's own start is recorded (the run is a spawned task), so
    // waiting for the count is the fact to wait on — not a sleep.
    let deadline = Instant::now() + Duration::from_secs(5);
    while gate.started_count() < 2 {
        assert!(
            Instant::now() < deadline,
            "两胎都要真的交到 runner 手里：{:?}",
            gate.started
        );
        tokio::task::yield_now().await;
        tokio::time::sleep(Duration::from_millis(2)).await;
    }
    gate.release("普通一胎").await;
    gate.release("后台一胎").await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn detach_is_refused_while_the_school_is_off() {
    let root = temp_root("school-off");
    let store = open_store(&root);
    seed_connections(&store, connections_document(false));
    let (service, gate) = service_with(&root, &store, 2, 32);
    let parent = ParentScope::turn("turn:off", "session:parent", root.join("workspace"), 32);
    // No role on purpose: with a role, the school being off refuses the *role* first
    // (`RoleNotAvailable`), and this case is about the detach flag's own authorization.
    let error = service
        .spawn(&parent, request("后台一胎", true, None))
        .await
        .expect_err("detach without an authorized school must be refused");
    assert!(
        matches!(error, TaskError::DetachNotAuthorized),
        "the refusal has to name the missing authorization, got {error:?}"
    );
    assert!(
        store
            .task_children("turn:off")
            .expect("children read")
            .is_empty(),
        "a refused detach must not leave a row"
    );
    assert_eq!(gate.started_count(), 0, "nothing may have started");
}

// ---------------------------------------------------------------------------
// ② 父结束：detached 继续、池与状态不提前回收；非 detached 的老路不变
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_parent_finish_keeps_a_detached_child_and_its_pool() {
    let root = temp_root("finish");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, gate) = service_with(&root, &store, 2, 32);
    let parent = ParentScope::turn("turn:finish", "session:parent", root.join("workspace"), 32);
    let detached = service
        .spawn(&parent, request("后台一胎", true, Some("executor")))
        .await
        .expect("spawn");
    wait_phase(&service, &detached.task_id, ChildPhase::Running).await;

    let finish = service.finish_after_terminal("turn:finish").await;
    assert_eq!(
        finish.continued,
        vec![detached.task_id.clone()],
        "a detached child is what continues past the parent's normal end"
    );
    assert!(finish.cancelled.is_empty(), "{finish:?}");
    assert!(!finish.quiescent, "it is still running: not quiescent");

    let end = service.end_turn("turn:finish");
    assert!(end.kept, "the turn's pool/state must be kept: {end:?}");
    assert_eq!(
        end.released, 0,
        "nothing may be released while it runs: {end:?}"
    );
    assert_eq!(end.live_children, 1);

    // 父已经结束了，这一胎却还在跑：它是被 detach 保下来的那一胎（事件证据，不是时长）。
    assert!(
        gate.released().is_empty(),
        "the child must not have been released yet when the parent ended"
    );
    // 还能继续花：放行之后它真的收口；收口后那一回合的状态才被回收（池最后才结算）。
    gate.release("后台一胎").await;
    wait_row_state(&store, "turn:finish", &detached.task_id, "settled").await;
    assert_eq!(
        gate.released().len(),
        1,
        "the child ran to its own end after the parent delivered"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_parent_finish_still_cancels_children_that_did_not_detach() {
    let root = temp_root("finish-plain");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, gate) = service_with(&root, &store, 2, 32);
    let parent = ParentScope::turn("turn:plain", "session:parent", root.join("workspace"), 32);
    let plain = service
        .spawn(&parent, request("普通一胎", false, Some("executor")))
        .await
        .expect("spawn");
    wait_phase(&service, &plain.task_id, ChildPhase::Running).await;

    let finish = service.finish_after_terminal("turn:plain").await;
    assert_eq!(
        finish.cancelled,
        vec![plain.task_id.clone()],
        "the old default (CancelRemaining) has to stay for a child that did not detach"
    );
    assert!(finish.continued.is_empty(), "{finish:?}");
    let _ = gate.started_count();
}

/// 父正常结束**不许**丢掉一个还没拿到名额的 detached child。
///
/// 这一胎是在鱼群开着时被接受的，只是每个名额都占着；回合结束不是用户按 Stop，它应当等到
/// 名额空出来再跑，而不是被记成"没开始就取消"。顺序按真实生产的次序：`end_turn` 在回合
/// runner 返回时先跑，终态钩子里的 `finish_after_terminal` 是随后 spawn 的——两处都不许把
/// 它排空。
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_parent_finish_keeps_a_queued_detached_child_that_starts_on_the_freed_slot() {
    let root = temp_root("finish-queue");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, gate) = service_with(&root, &store, 1, 32);
    let turn = "turn:finish-queue";
    let parent = ParentScope::turn(turn, "session:parent", root.join("workspace"), 32);
    let first = service
        .spawn(&parent, request("后台一胎", true, Some("executor")))
        .await
        .expect("spawn");
    wait_phase(&service, &first.task_id, ChildPhase::Running).await;
    wait_started(&gate, 1).await;
    let behind = service
        .spawn(&parent, request("后台二娃", true, Some("executor")))
        .await
        .expect("a queued detached spawn is accepted");
    assert_eq!(behind.status, "queued");
    wait_phase(&service, &behind.task_id, ChildPhase::Queued).await;

    let end = service.end_turn(turn);
    assert!(
        end.kept,
        "a queued child still needs the turn's pool: {end:?}"
    );
    assert_eq!(end.live_children, 2, "{end:?}");
    let finish = service.finish_after_terminal(turn).await;
    assert!(
        finish.continued.contains(&first.task_id) && finish.continued.contains(&behind.task_id),
        "both detached children continue past a normal end: {finish:?}"
    );
    assert!(
        finish.cancelled.is_empty(),
        "a normal finish cancels no detached child: {finish:?}"
    );
    assert_eq!(
        service.child(&behind.task_id).map(|child| child.phase),
        Some(ChildPhase::Queued),
        "the unfinished child is still waiting for its slot, not cancelled"
    );
    let row = durable_row(&store, turn, &behind.task_id);
    assert_eq!(row.state, "queued", "the record keeps saying queued");
    assert!(row.detached, "the durable detach flag is the authorization");
    let tree = service.tree(turn);
    let listed = tree["children"]
        .as_array()
        .expect("children")
        .iter()
        .find(|child| child["taskId"] == serde_json::json!(behind.task_id))
        .expect("the queued child is in the list");
    assert_eq!(listed["phase"], serde_json::json!("queued"), "{listed}");
    assert_eq!(listed["detached"], serde_json::json!(true), "{listed}");
    assert_eq!(
        gate.started_count(),
        1,
        "a preserved child must not jump the cap: {:?}",
        gate.started
    );

    gate.release("后台一胎").await;
    wait_phase(&service, &behind.task_id, ChildPhase::Running).await;
    wait_started(&gate, 2).await;
    wait_row_state(&store, turn, &behind.task_id, "running").await;
    gate.release("后台二娃").await;
    wait_row_state(&store, turn, &behind.task_id, "settled").await;
    let results = store.task_results(turn).expect("results");
    let result = results
        .iter()
        .find(|result| result.task_id == behind.task_id)
        .expect("the preserved child recorded its own result");
    assert_eq!(result.kind, "committed", "{result:?}");
    let deadline = Instant::now() + Duration::from_secs(10);
    while service.held_turn_count() != 0 {
        assert!(
            Instant::now() < deadline,
            "the turn's state must be reclaimed once its last child settled"
        );
        tokio::time::sleep(Duration::from_millis(5)).await;
    }
}

/// 名额满了以后被压住的 detached child，在父结束时仍然按顺序等着。
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_parent_finish_with_a_full_school_keeps_the_queued_child_in_order() {
    let root = temp_root("finish-full");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, gate) = service_with(&root, &store, 2, 32);
    let turn = "turn:finish-full";
    let parent = ParentScope::turn(turn, "session:parent", root.join("workspace"), 32);
    let first = service
        .spawn(&parent, request("后台一胎", true, Some("executor")))
        .await
        .expect("spawn");
    let second = service
        .spawn(&parent, request("后台二娃", true, Some("executor")))
        .await
        .expect("spawn");
    wait_phase(&service, &first.task_id, ChildPhase::Running).await;
    wait_phase(&service, &second.task_id, ChildPhase::Running).await;
    wait_started(&gate, 2).await;
    let third = service
        .spawn(&parent, request("后台三娃", true, Some("executor")))
        .await
        .expect("spawn");
    wait_phase(&service, &third.task_id, ChildPhase::Queued).await;
    assert_eq!(gate.started_count(), 2, "the cap is still two");

    let finish = service.finish_after_terminal(turn).await;
    assert_eq!(finish.continued.len(), 3, "{finish:?}");
    assert!(finish.cancelled.is_empty(), "{finish:?}");
    assert_eq!(
        service.child(&third.task_id).map(|child| child.phase),
        Some(ChildPhase::Queued)
    );

    gate.release("后台一胎").await;
    wait_phase(&service, &third.task_id, ChildPhase::Running).await;
    wait_started(&gate, 3).await;
    gate.release("后台二娃").await;
    gate.release("后台三娃").await;
    wait_row_state(&store, turn, &third.task_id, "settled").await;
}

/// 唯一在跑的是普通 child、排队的是 detached child：父正常结束取消普通那一胎（老默认），
/// 但被取消腾出来的名额属于排队的那一胎——它必须在结束之后真的跑起来。
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_parent_finish_cancels_the_plain_sibling_but_keeps_the_queued_detached_one() {
    let root = temp_root("finish-queued-detached");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, gate) = service_with(&root, &store, 1, 32);
    let turn = "turn:finish-queued-detached";
    let parent = ParentScope::turn(turn, "session:parent", root.join("workspace"), 32);
    let plain = service
        .spawn(&parent, request("普通一胎", false, Some("executor")))
        .await
        .expect("spawn");
    wait_phase(&service, &plain.task_id, ChildPhase::Running).await;
    wait_started(&gate, 1).await;
    let behind = service
        .spawn(&parent, request("后台二娃", true, Some("executor")))
        .await
        .expect("spawn");
    wait_phase(&service, &behind.task_id, ChildPhase::Queued).await;

    let finish = service.finish_after_terminal(turn).await;
    assert_eq!(
        finish.cancelled,
        vec![plain.task_id.clone()],
        "a child that did not detach keeps the old default: {finish:?}"
    );
    assert_eq!(
        finish.continued,
        vec![behind.task_id.clone()],
        "the only detached child is queued, and it is the one that continues: {finish:?}"
    );
    wait_phase(&service, &behind.task_id, ChildPhase::Running).await;
    wait_started(&gate, 2).await;
    let plain_row = durable_row(&store, turn, &plain.task_id);
    assert_eq!(plain_row.state, "settled", "the plain sibling was stopped");
    let results = store.task_results(turn).expect("results");
    let plain_result = results
        .iter()
        .find(|result| result.task_id == plain.task_id)
        .expect("the plain child's result");
    assert_eq!(plain_result.kind, "cancelled", "{plain_result:?}");

    gate.release("后台二娃").await;
    wait_row_state(&store, turn, &behind.task_id, "settled").await;
}

/// 用户按 Stop 仍然收走全部，包括排队中的 detached child——正常结束留下的队列不是免死金牌。
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_user_stop_still_cancels_a_queued_detached_child() {
    let root = temp_root("stop-queued");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, gate) = service_with(&root, &store, 1, 32);
    let turn = "turn:stop-queued";
    let parent = ParentScope::turn(turn, "session:parent", root.join("workspace"), 32);
    let first = service
        .spawn(&parent, request("后台一胎", true, Some("executor")))
        .await
        .expect("spawn");
    wait_phase(&service, &first.task_id, ChildPhase::Running).await;
    wait_started(&gate, 1).await;
    let behind = service
        .spawn(&parent, request("后台二娃", true, Some("executor")))
        .await
        .expect("spawn");
    wait_phase(&service, &behind.task_id, ChildPhase::Queued).await;
    let kept = service.finish_after_terminal(turn).await;
    assert_eq!(kept.continued.len(), 2, "{kept:?}");

    let report = service.cancel_parent(turn).await;
    assert!(report.settled >= 2, "the stop settles both: {report:?}");
    for task_id in [&first.task_id, &behind.task_id] {
        assert!(
            service
                .child(task_id)
                .map(|child| child.phase.is_terminal())
                .unwrap_or(true),
            "a stop must leave no child alive: {task_id}"
        );
        wait_row_state(&store, turn, task_id, "settled").await;
    }
    let results = store.task_results(turn).expect("results");
    let stopped = results
        .iter()
        .find(|result| result.task_id == behind.task_id)
        .expect("the queued child's result");
    assert_eq!(stopped.kind, "cancelled", "{stopped:?}");
    assert!(
        stopped.summary.contains("had not started"),
        "the record says it never ran: {}",
        stopped.summary
    );
}

// ---------------------------------------------------------------------------
// ③ 后台仍受 cap / 预算约束
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn detached_children_still_obey_the_child_cap() {
    let root = temp_root("cap");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, gate) = service_with(&root, &store, 1, 32);
    let parent = ParentScope::turn("turn:cap", "session:parent", root.join("workspace"), 32);
    let first = service
        .spawn(&parent, request("后台一胎", true, Some("executor")))
        .await
        .expect("spawn");
    wait_phase(&service, &first.task_id, ChildPhase::Running).await;
    wait_started(&gate, 1).await;
    let second = service
        .spawn(&parent, request("后台再来一胎", true, Some("executor")))
        .await
        .expect("a queued spawn is accepted, not refused");
    wait_phase(&service, &second.task_id, ChildPhase::Queued).await;
    assert_eq!(
        gate.started_count(),
        1,
        "detach must not buy a second parallel slot: {:?}",
        gate.started
    );
    gate.release("后台一胎").await;
    wait_phase(&service, &second.task_id, ChildPhase::Running).await;
    gate.release("后台再来一胎").await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_detached_child_still_spends_the_shared_pool() {
    let root = temp_root("pool");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, gate) = service_with(&root, &store, 2, 2);
    let parent = ParentScope::turn("turn:pool", "session:parent", root.join("workspace"), 2);
    let first = service
        .spawn(&parent, request("后台一胎", true, Some("executor")))
        .await
        .expect("the first child takes the whole pool");
    wait_phase(&service, &first.task_id, ChildPhase::Running).await;
    let error = service
        .spawn(
            &parent,
            SpawnRequest {
                task: "后台再来一胎".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: TaskBudget::requests(1),
                deadline_ms: None,
                role_id: Some("executor".to_string()),
                detach: true,
                origin: Default::default(),
            },
        )
        .await
        .expect_err("the pool cannot cover a second child");
    let text = error.to_string();
    assert!(
        text.contains("budget") || text.contains("pool"),
        "the refusal has to name the pool: {text}"
    );
    let _ = gate;
}

// ---------------------------------------------------------------------------
// ⑤ 父回合那 20 s 的等待：它读的就是 `still_running`，而 detach 不进这个数
// ---------------------------------------------------------------------------

/// One durable child row in the store, in the shape `TaskService::spawn` writes.
fn seed_child_row(store: &Store, turn: &str, session: &str, task_id: &str, detached: bool) {
    store
        .task_record_spawn(TaskChildRow {
            task_id: task_id.to_string(),
            parent_turn_id: turn.to_string(),
            parent_session_id: session.to_string(),
            child_session_id: format!("{session}--{task_id}"),
            workspace_mode: "read_only".to_string(),
            allowed_paths: Vec::new(),
            reserved_requests: 2,
            state: "running".to_string(),
            created_at: pet_kernel::time::now_rfc3339_millis(),
            updated_at: pet_kernel::time::now_rfc3339_millis(),
            role_id: Some("executor".to_string()),
            role_name: Some("力工肥鱼".to_string()),
            role_kind: Some("executor".to_string()),
            role_model_connection_id: Some("conn:work".to_string()),
            role_model_id: Some("work-model".to_string()),
            model_provider: Some("openai-compatible:conn:work".to_string()),
            model_connection_id: Some("conn:work".to_string()),
            model_id: Some("work-model".to_string()),
            model_protocol: Some("openai_chat".to_string()),
            config_revision: Some(1),
            brief: None,
            exec_snapshot: None,
            detached,
            wall_clock_ms: None,
            tool_time_ms: None,
            origin: None,
        })
        .expect("row written");
}

/// The parent's closing wait is `while still_running > 0`; this is the number it reads, and a
/// detached child must not be in it — while a child that did not detach still is (old behaviour).
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_close_wait_counts_plain_children_but_not_detached_ones() {
    use pet_harness::child_results::StoreChildResults;
    use pet_kernel::ports::{ChildResultSource, ChildTurnScope};

    let root = temp_root("wait");
    let store = open_store(&root);
    let scope = ChildTurnScope {
        turn_id: "turn:wait".to_string(),
        session_id: "session:parent".to_string(),
        branch_id: "branch:main".to_string(),
    };
    let source = StoreChildResults::new(store.clone());

    seed_child_row(&store, "turn:wait", "session:parent", "task:plain", false);
    assert_eq!(
        source.still_running(&scope),
        1,
        "a child that did not detach still holds the parent's close wait — nothing changed there"
    );

    seed_child_row(&store, "turn:wait", "session:parent", "task:detached", true);
    assert_eq!(
        source.still_running(&scope),
        1,
        "the detached child must not be counted: the wait is what detach exists to skip"
    );

    // And with only detached children left, there is nothing to wait for at all.
    {
        let database = root.join("store").join("harness.sqlite3");
        let connection = rusqlite::Connection::open(&database).expect("open store");
        connection
            .execute(
                "UPDATE task_children SET state = 'settled' WHERE task_id = 'task:plain'",
                [],
            )
            .expect("settle the plain child");
    }
    assert_eq!(
        source.still_running(&scope),
        0,
        "one running detached child: the parent pays no wait"
    );
}

/// A queued non-detached child is still not settled: the closing wait must hold for it too,
/// so a reviewer that was accepted into the queue is never silently skipped at delivery.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_close_wait_also_counts_a_queued_plain_child() {
    use pet_harness::child_results::StoreChildResults;
    use pet_kernel::ports::{ChildResultSource, ChildTurnScope};

    let root = temp_root("wait-queued");
    let store = open_store(&root);
    seed_child_row(
        &store,
        "turn:queued",
        "session:parent",
        "task:queued",
        false,
    );
    let database = root.join("store").join("harness.sqlite3");
    let connection = rusqlite::Connection::open(&database).expect("open store");
    connection
        .execute(
            "UPDATE task_children SET state = 'queued' WHERE task_id = 'task:queued'",
            [],
        )
        .expect("queue the child");
    let scope = ChildTurnScope {
        turn_id: "turn:queued".to_string(),
        session_id: "session:parent".to_string(),
        branch_id: "branch:main".to_string(),
    };
    let source = StoreChildResults::new(store.clone());
    assert_eq!(
        source.still_running(&scope),
        1,
        "a queued child that did not detach still holds the parent's close wait"
    );
}

/// The same fact where it matters: a real parent turn, over the real source, with a detached
/// child still running.
///
/// What the assertion is *not*: a wall-clock threshold. The loop's wait is literally
/// `while still_running > 0 { … }`, so "no wait" is proved by the number the wait keys on being
/// zero, plus the observable consequences — the parent asked the model exactly once (it was not
/// re-asked with a folded result), and the child's durable row is untouched afterwards.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_parent_turn_with_a_detached_child_delivers_without_waiting_for_it() {
    use pet_harness::child_results::StoreChildResults;
    use pet_kernel::ports::PermissionMode;
    use pet_kernel::{AcceptOutcome, DedupKey, Identity};
    use pet_loop::{
        ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
        TurnControl, TurnRequest,
    };
    use pet_permission::PolicyConfig;
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};

    let root = temp_root("parent");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    seed_child_row(&store, "turn:parent", "session:parent", "task:child", true);

    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("the parent's own answer"),
    ])));
    let mut config = LoopConfig {
        provider_id: provider.script().provider_id.clone(),
        model_id: provider.script().model_id.clone(),
        mode: PermissionMode::Interactive,
        interactive: true,
        ui_available: true,
        ..LoopConfig::default()
    };
    config.budget.max_tokens = None;
    let identity = Identity::new(
        "profile:f3b",
        "instance:f3b",
        1,
        "backend:local-harness",
        "session:parent",
        "branch:main",
    )
    .with_turn("turn:parent");
    let runner = pet_loop::TurnRunner::new(
        store.clone(),
        Arc::clone(&provider) as Arc<dyn pet_kernel::ports::Provider>,
        pet_tools::registry(&workspace),
        PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&workspace), 1)
            .journal_root(&pet_kernel::paths::display_path(&root.join("store"))),
        Arc::new(ProcessVerifier::new()),
        config,
    )
    .with_child_results(Arc::new(StoreChildResults::new(store.clone())));

    let payload = serde_json::json!({"text": "deliver my answer"});
    let dedup = DedupKey::from_identity(&identity, "submission:parent");
    let receipt = match store
        .accept_submission(&dedup, &payload, "receipt:parent", None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
    };
    let request = TurnRequest {
        identity: identity.clone(),
        submission_id: "submission:parent".to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: "deliver my answer".to_string(),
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
        .expect("the turn runs");

    assert_eq!(
        provider.call_count(),
        1,
        "the parent was re-asked, so it waited for something it should not have waited for"
    );
    let row = durable_row(&store, "turn:parent", "task:child");
    assert_eq!(
        row.state, "running",
        "the parent's delivery must not cancel or settle a detached child"
    );
}

// ---------------------------------------------------------------------------
// ④ Stop 整群 / 单停 / 重启：三种动作品质分开
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_user_stop_takes_the_detached_children_with_it() {
    let root = temp_root("stop");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, gate) = service_with(&root, &store, 2, 32);
    let parent = ParentScope::turn("turn:stop", "session:parent", root.join("workspace"), 32);
    let detached = service
        .spawn(&parent, request("后台一胎", true, Some("executor")))
        .await
        .expect("spawn");
    wait_phase(&service, &detached.task_id, ChildPhase::Running).await;
    // 先让它正常结束过一次父回合（detached 继续），再按 Stop：两者不是同一个动作。
    let finish = service.finish_after_terminal("turn:stop").await;
    assert_eq!(finish.continued, vec![detached.task_id.clone()]);

    let report = service.cancel_parent("turn:stop").await;
    assert!(
        report.settled >= 1,
        "the stop has to settle the detached child too: {report:?}"
    );
    let child = service.child(&detached.task_id).expect("child");
    assert!(
        child.phase.is_terminal(),
        "a stop must not leave a detached child running: {:?}",
        child.phase
    );
    let _ = gate;
}

/// A stop that happens **before** the turn's terminal must not be undone by the terminal's own
/// settlement path: a stopped turn grants no background authorization, even for a detached child.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_stop_before_the_terminal_keeps_the_detached_child_stopped() {
    let root = temp_root("stop-first");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, gate) = service_with(&root, &store, 2, 32);
    let parent = ParentScope::turn(
        "turn:stop-first",
        "session:parent",
        root.join("workspace"),
        32,
    );
    let detached = service
        .spawn(&parent, request("后台一胎", true, Some("executor")))
        .await
        .expect("spawn");
    wait_phase(&service, &detached.task_id, ChildPhase::Running).await;

    // The stop path (`Harness::cancel` -> `cancel_parent`), then the turn's own terminal.
    let _ = service.cancel_parent("turn:stop-first").await;
    let finish = service.finish_after_terminal("turn:stop-first").await;
    assert!(
        finish.continued.is_empty(),
        "a stopped turn must not let a detached child continue: {finish:?}"
    );
    wait_row_state(&store, "turn:stop-first", &detached.task_id, "settled").await;
    assert!(
        gate.released().is_empty(),
        "the child was stopped, never released to finish its work"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_single_stop_only_stops_the_one_it_names() {
    let root = temp_root("single");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, gate) = service_with(&root, &store, 2, 32);
    let parent = ParentScope::turn("turn:single", "session:parent", root.join("workspace"), 32);
    let first = service
        .spawn(&parent, request("后台一胎", true, Some("executor")))
        .await
        .expect("spawn");
    let second = service
        .spawn(&parent, request("后台二胎", true, Some("executor")))
        .await
        .expect("spawn");
    wait_phase(&service, &first.task_id, ChildPhase::Running).await;
    wait_phase(&service, &second.task_id, ChildPhase::Running).await;
    assert!(
        service.cancel(&first.task_id),
        "the single stop is accepted"
    );
    wait_phase(&service, &first.task_id, ChildPhase::Settled).await;
    assert_eq!(
        service.child(&second.task_id).expect("second").phase,
        ChildPhase::Running,
        "a single stop must not touch its sibling"
    );
    gate.release("后台二胎").await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_restart_marks_a_running_detached_child_unknown_and_never_reruns_it() {
    let root = temp_root("restart");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    // 上一进程留下的行：running + detached。
    store
        .task_record_spawn(TaskChildRow {
            task_id: "task:left-behind".to_string(),
            parent_turn_id: "turn:old".to_string(),
            parent_session_id: "session:parent".to_string(),
            child_session_id: "session:child".to_string(),
            workspace_mode: "read_only".to_string(),
            allowed_paths: Vec::new(),
            reserved_requests: 2,
            state: "running".to_string(),
            created_at: pet_kernel::time::now_rfc3339_millis(),
            updated_at: pet_kernel::time::now_rfc3339_millis(),
            role_id: Some("executor".to_string()),
            role_name: Some("力工肥鱼".to_string()),
            role_kind: Some("executor".to_string()),
            role_model_connection_id: Some("conn:work".to_string()),
            role_model_id: Some("work-model".to_string()),
            model_provider: Some("openai-compatible:conn:work".to_string()),
            model_connection_id: Some("conn:work".to_string()),
            model_id: Some("work-model".to_string()),
            model_protocol: Some("openai_chat".to_string()),
            config_revision: Some(1),
            brief: None,
            exec_snapshot: None,
            detached: true,
            wall_clock_ms: None,
            tool_time_ms: None,
            origin: None,
        })
        .expect("row written");

    let (service, gate) = service_with(&root, &store, 2, 32);
    let report = service.reconcile_after_restart();
    assert!(
        report.unknown.iter().any(|id| id == "task:left-behind"),
        "a running row from a previous process is unknown now: {report:?}"
    );
    assert_eq!(
        durable_row(&store, "turn:old", "task:left-behind").state,
        "unknown"
    );
    assert_eq!(gate.runs(), 0, "a restart must not re-run anything");
    let resumed = service
        .resume_child("turn:old", "session:parent", "task:left-behind", "继续")
        .await
        .expect_err("an unknown child must never be resumed");
    assert!(
        matches!(resumed, TaskError::NotResumable { .. }),
        "resuming an unknown detached child has to be refused, got {resumed:?}"
    );
    assert_eq!(gate.runs(), 0, "a refused resume must not run anything");
}

/// One durable row, written the way a **previous process** would have left it.
fn seed_row_in_state(store: &Store, turn: &str, task_id: &str, state: &str) {
    store
        .task_record_spawn(TaskChildRow {
            task_id: task_id.to_string(),
            parent_turn_id: turn.to_string(),
            parent_session_id: "session:parent".to_string(),
            child_session_id: format!("session:parent::{task_id}"),
            workspace_mode: "read_only".to_string(),
            allowed_paths: Vec::new(),
            reserved_requests: 1,
            state: state.to_string(),
            created_at: pet_kernel::time::now_rfc3339_millis(),
            updated_at: pet_kernel::time::now_rfc3339_millis(),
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
            origin: None,
        })
        .expect("row written");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_restart_settles_what_was_left_unsettled_and_leaves_a_settled_row_alone() {
    let root = temp_root("restart-settle");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    // 上一进程留下的两行：一行还在飞，一行已经收口过。
    seed_row_in_state(&store, "turn:old", "task:left-running", "running");
    seed_row_in_state(&store, "turn:old", "task:already-settled", "settled");

    let (service, gate) = service_with(&root, &store, 2, 32);
    let report = service.reconcile_after_restart();

    assert_eq!(
        report.unknown,
        vec!["task:left-running".to_string()],
        "只有上一进程真的留在飞的那一行被结算：{report:?}"
    );
    assert!(
        report.recovered.is_empty(),
        "这两行都没有已落盘的结果可回收：{report:?}"
    );
    assert!(report.rerun.is_empty(), "重启从不重跑任何东西：{report:?}");
    assert!(
        report.kept_live.is_empty(),
        "这个进程一个孩子都不持有：{report:?}"
    );
    assert_eq!(
        durable_row(&store, "turn:old", "task:left-running").state,
        "unknown",
        "留在 running 的行必须被结算成 unknown，不能继续谎报在飞"
    );
    assert_eq!(
        durable_row(&store, "turn:old", "task:already-settled").state,
        "settled",
        "已经 settled 的行一个字都不许改"
    );
    let results = store.task_results("turn:old").expect("results");
    assert_eq!(results.len(), 1, "只有被结算的那一行写下结果：{results:?}");
    let recorded = results
        .iter()
        .find(|result| result.task_id == "task:left-running")
        .expect("the settled row's result");
    assert_eq!(recorded.kind, "unknown");
    assert!(
        results
            .iter()
            .all(|result| result.task_id != "task:already-settled"),
        "已收口的行不会被补一条结果：{results:?}"
    );
    assert_eq!(gate.runs(), 0, "结算不是重跑：runner 一次都没进");
}

#[tokio::test]
async fn restart_during_resume_does_not_reuse_the_previous_result() {
    let root = temp_root("restart-resume");
    let store = open_store(&root);
    let turn = "turn:resume";
    let task = "task:resumed";
    seed_row_in_state(&store, turn, task, "settled");
    seed_result(&store, turn, task, 1, "previous run");
    let now = pet_kernel::time::now_rfc3339_millis();
    assert_eq!(store.task_begin_run(task, 1, &now).unwrap(), Some(2));

    let (service, gate) = service_with(&root, &store, 1, 32);
    let report = service.reconcile_after_restart_checked().unwrap();
    assert_eq!(report.unknown, [task], "{report:?}");
    assert!(report.recovered.is_empty());
    assert_eq!(durable_row(&store, turn, task).state, "unknown");
    let results = store.task_results(turn).unwrap();
    assert_eq!(results.len(), 2);
    assert!(results
        .iter()
        .any(|r| r.result_revision == 1 && r.summary == "previous run"));
    assert!(results
        .iter()
        .any(|r| r.result_revision == 2 && r.kind == "unknown"));
    assert_eq!(gate.runs(), 0);
}

#[tokio::test]
async fn detached_settlement_retry_admits_the_next_child_after_parent_end() {
    let root = temp_root("retry-queue");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, gate) = service_with(&root, &store, 1, 32);
    let turn = "turn:retry-queue";
    let parent = ParentScope::turn(turn, "session:parent", root.join("workspace"), 32);
    let first = service
        .spawn(&parent, request("first", true, Some("executor")))
        .await
        .unwrap();
    wait_started(&gate, 1).await;
    let next = service
        .spawn(&parent, request("second", true, Some("executor")))
        .await
        .unwrap();
    assert_eq!(next.status, "queued");
    assert!(service.end_turn(turn).kept);
    assert_eq!(service.finish_after_terminal(turn).await.continued.len(), 2);

    let raw = refuse_settle_writes(&root);
    gate.release("first").await;
    wait_settle_attempt(&service, &first.task_id).await;
    assert!(service.settlement_failure(&first.task_id).is_some());
    assert_eq!(durable_row(&store, turn, &next.task_id).state, "queued");
    assert_eq!(gate.runs(), 1);
    raw.execute_batch("DROP TRIGGER refuse_task_settle")
        .unwrap();

    wait_started(&gate, 2).await;
    assert_eq!(durable_row(&store, turn, &first.task_id).state, "settled");
    gate.release("second").await;
    wait_row_state(&store, turn, &next.task_id, "settled").await;
    let results = store.task_results(turn).unwrap();
    assert_eq!(results.len(), 2);
    assert!(results.iter().all(|r| r.kind == "committed"));
    assert_eq!(gate.runs(), 2);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_reconcile_in_a_second_service_leaves_a_live_child_of_the_first_alone() {
    let root = temp_root("restart-live");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (running, gate) = service_with(&root, &store, 2, 32);
    let parent = ParentScope::turn("turn:live", "session:parent", root.join("workspace"), 32);
    let child = running
        .spawn(&parent, request("后台二胎", true, Some("executor")))
        .await
        .expect("spawn");
    wait_phase(&running, &child.task_id, ChildPhase::Running).await;

    // 同一个库上的第二个 service（"重建"或"同进程再开一份"的等价物）：它不持有这个孩子，
    // 但行说 running。它不许把别人的活孩子判成 unknown。
    let (second, second_gate) = service_with(&root, &store, 2, 32);
    let report = second.reconcile_after_restart();
    assert_eq!(
        report.kept_live,
        vec![child.task_id.clone()],
        "行属于本进程活着的孩子：跳过并如实报出来：{report:?}"
    );
    assert!(report.unknown.is_empty(), "{report:?}");
    assert_eq!(
        durable_row(&store, "turn:live", &child.task_id).state,
        "running",
        "活着的孩子那一行不许被结算"
    );

    // 第一个 service 依旧能把它正常收口：跳过不等于弄坏。
    gate.release("后台二胎").await;
    wait_phase(&running, &child.task_id, ChildPhase::Settled).await;
    wait_row_state(&store, "turn:live", &child.task_id, "settled").await;
    assert_eq!(second_gate.runs(), 0, "第二个 service 一行都没跑");
}

/// Opens a harness on `root` the way a **new process** would (the store lease is the boundary:
/// the previous harness has to be gone before this one gets it).
fn open_harness_at(root: &Path) -> pet_harness::Harness {
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        let mut config =
            pet_harness::HarnessConfig::new(root.join("store"), root.join("workspace"));
        config.profile_id = "profile:restart-start".to_string();
        config.instance_id = "instance:restart-start".to_string();
        match pet_harness::Harness::open(config) {
            Ok(harness) => return harness,
            Err(error) => {
                assert!(
                    Instant::now() < deadline,
                    "the restarted harness never got the lease: {error}"
                );
                std::thread::sleep(Duration::from_millis(25));
            }
        }
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_harness_start_settles_the_rows_the_previous_process_left_running() {
    let root = temp_root("harness-start");
    // 第一个进程：写下两行（一行在飞、一行已收口），然后整个退出（租约随之落地）。
    {
        let first = open_harness_at(&root);
        let store = first.store();
        seed_row_in_state(store, "turn:harness", "task:left-running", "running");
        seed_row_in_state(store, "turn:harness", "task:already-settled", "settled");
    }

    // 第二个进程：生产启动点就是这一次 `Harness::open`——不需要谁记得手动调 reconcile。
    let restarted = open_harness_at(&root);
    let store = restarted.store();
    assert_eq!(
        durable_row(store, "turn:harness", "task:left-running").state,
        "unknown",
        "上一进程留在 running 的行，在启动时就该被结算"
    );
    assert_eq!(
        durable_row(store, "turn:harness", "task:already-settled").state,
        "settled",
        "已经 settled 的行不许被启动流程改写"
    );
    let results = store.task_results("turn:harness").expect("results");
    assert_eq!(
        results.len(),
        1,
        "启动只给被结算的那一行补结果：{results:?}"
    );
    assert_eq!(results[0].task_id, "task:left-running");
    assert_eq!(results[0].kind, "unknown");
    assert_eq!(
        store.task_children("turn:harness").expect("rows").len(),
        2,
        "启动不新增任何孩子（不替上一进程补跑）"
    );
}

// ---------------------------------------------------------------------------
// ⑤b durable lifecycle：queue 遗留、启动错误、会话边界、run generation
// ---------------------------------------------------------------------------

/// A row the previous process left **queued** must reach an explicit terminal outcome.
///
/// `queued` says "accepted, waiting for a slot". The process that queued it is gone, so nobody
/// will ever admit it: leaving the row `queued` is the durable record claiming work is still
/// coming. The honest terminal is "it never started" — a `cancelled` result with no requests
/// spent — and it must not be re-run by the restart.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_queued_row_left_by_a_dead_process_becomes_an_explicit_not_started_terminal() {
    let root = temp_root("restart-queued");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    seed_row_in_state(&store, "turn:old", "task:left-queued", "queued");

    let (service, gate) = service_with(&root, &store, 2, 32);
    let report = service.reconcile_after_restart();

    assert!(
        report.unknown.is_empty(),
        "排队的孩子从没跑过，不许被算成 unknown：{report:?}"
    );
    assert_eq!(
        report.not_started,
        vec!["task:left-queued".to_string()],
        "被结算成 not-started 的那一行要点名报出来：{report:?}"
    );
    assert!(report.rerun.is_empty(), "重启不重跑任何东西：{report:?}");
    assert_eq!(
        durable_row(&store, "turn:old", "task:left-queued").state,
        "settled",
        "没人会再来放行它，所以它必须有一个终态，而不是永远 queued：{report:?}"
    );
    let results = store.task_results("turn:old").expect("results");
    let recorded = results
        .iter()
        .find(|result| result.task_id == "task:left-queued")
        .unwrap_or_else(|| panic!("the queued row needs a recorded outcome: {results:?}"));
    assert_eq!(
        recorded.kind, "cancelled",
        "没跑过是 cancelled（不是 failed、不是 unknown）：{recorded:?}"
    );
    assert!(
        recorded.summary.contains("not started") || recorded.summary.contains("never started"),
        "结果必须说明它从没开始过：{recorded:?}"
    );
    assert_eq!(recorded.requests_used, 0, "没跑过就没花过预算");
    assert_eq!(gate.runs(), 0, "重启不许自己执行任何一胎");
}

/// A store that refuses the settlement write must fail the **open**, not be swallowed.
///
/// This is the difference between "the previous process' rows were settled" and "we started
/// anyway and the rows still say `running`". The failure is injected with a trigger on the
/// durable state column, which is exactly the write the recovery pass has to make.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_store_error_during_startup_recovery_fails_the_open_instead_of_pretending() {
    let root = temp_root("harness-start-error");
    {
        let first = open_harness_at(&root);
        seed_row_in_state(
            first.store(),
            "turn:harness",
            "task:left-running",
            "running",
        );
        let database = pet_store::schema::db_path(&root.join("store"));
        let raw = rusqlite::Connection::open(&database).expect("raw connection");
        raw.execute_batch(
            "CREATE TRIGGER refuse_task_settle BEFORE UPDATE OF state ON task_children \
             BEGIN SELECT RAISE(ABORT, 'settle refused for this test'); END;",
        )
        .expect("the fault is injected");
    }

    let mut config = pet_harness::HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = "profile:restart-start".to_string();
    config.instance_id = "instance:restart-start".to_string();
    let error = match pet_harness::Harness::open(config) {
        Ok(_) => panic!("a recovery write that failed must not be reported as a healthy start"),
        Err(error) => error,
    };
    assert!(
        error.to_string().contains("settle refused for this test"),
        "the refusal has to be the reason the store gave: {error}"
    );

    // Nothing was half-written: the row still says what the dead process left it as.
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
        .expect("raw connection");
    let state: String = raw
        .query_row(
            "SELECT state FROM task_children WHERE task_id = 'task:left-running'",
            [],
            |row| row.get(0),
        )
        .expect("the row is still there");
    assert_eq!(state, "running", "a failed settlement leaves the row alone");

    // With the fault removed the very same start settles it: the failure was the only reason
    // the rows were not settled.
    raw.execute_batch("DROP TRIGGER refuse_task_settle")
        .expect("the fault is removed");
    drop(raw);
    let restarted = open_harness_at(&root);
    assert_eq!(
        durable_row(restarted.store(), "turn:harness", "task:left-running").state,
        "unknown",
        "the next start settles what the failed one could not"
    );
}

/// A durable row of another **conversation** is not this caller's to resume.
///
/// The row is reachable by turn id, and the answer must be "not your child" — not a reason that
/// repeats what that row's state is. Leaking `unknown`/`queued` here would tell a caller in a
/// different session what another conversation's child is doing.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn resuming_a_durable_row_from_another_parent_session_is_refused() {
    let root = temp_root("restart-session");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    store
        .task_record_spawn(TaskChildRow {
            task_id: "task:other-conversation".to_string(),
            parent_turn_id: "turn:shared".to_string(),
            // The turn is the same; the conversation is not.
            parent_session_id: "session:other".to_string(),
            child_session_id: "session:other::child".to_string(),
            workspace_mode: "read_only".to_string(),
            allowed_paths: Vec::new(),
            reserved_requests: 1,
            state: "unknown".to_string(),
            created_at: pet_kernel::time::now_rfc3339_millis(),
            updated_at: pet_kernel::time::now_rfc3339_millis(),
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
            origin: None,
        })
        .expect("row written");

    let (service, gate) = service_with(&root, &store, 2, 32);
    let refused = service
        .resume_child(
            "turn:shared",
            "session:mine",
            "task:other-conversation",
            "继续",
        )
        .await
        .expect_err("another conversation's child is not this caller's to resume");
    assert!(
        matches!(refused, TaskError::NotYourChild { .. }),
        "归属检查必须先于任何状态说明，got {refused:?}"
    );
    let spoken = refused.to_string();
    assert!(
        !spoken.contains("unknown") && !spoken.contains("settled") && !spoken.contains("queued"),
        "别会话的 durable 状态不许泄露：{spoken}"
    );
    assert_eq!(gate.runs(), 0, "被拒的 resume 什么都没跑");
}

// ---------------------------------------------------------------------------
// ⑥ C2：跨 turn 结果回收（同一 session/branch、按游标、一次且仅一次）
// ---------------------------------------------------------------------------

/// One parent turn row: the branch filter in the scoped queries joins through `turns`.
fn seed_turn(store: &Store, session: &str, branch: &str, turn: &str) {
    let identity = pet_kernel::Identity::new(
        "profile:f3b",
        "instance:f3b",
        1,
        "backend:local-harness",
        session,
        branch,
    )
    .with_turn(turn);
    store
        .record_turn_start(&identity, turn, None)
        .expect("turn recorded");
}

/// A delivered result under the turn that spawned the child.
fn seed_result(store: &Store, turn: &str, task_id: &str, revision: u64, summary: &str) {
    store
        .task_record_result(pet_store::TaskResultRow {
            task_id: task_id.to_string(),
            parent_turn_id: turn.to_string(),
            result_revision: revision,
            kind: "committed".to_string(),
            summary: summary.to_string(),
            result_ref: format!("blob:{task_id}-{revision}"),
            artifact_refs: "[]".to_string(),
            verification_state: "unverified".to_string(),
            base_digest: "sha256:base".to_string(),
            changed_paths: "[]".to_string(),
            requests_used: 1,
            recorded_at: "2026-11-22T00:00:01.000Z".to_string(),
            consumed_at: None,
            merge_committed_at: None,
            merge_claim_at: None,
        })
        .expect("result recorded");
}

fn scope_of(session: &str, branch: &str, turn: &str) -> pet_kernel::ports::ChildTurnScope {
    pet_kernel::ports::ChildTurnScope {
        turn_id: turn.to_string(),
        session_id: session.to_string(),
        branch_id: branch.to_string(),
    }
}

/// The root cause of C2, pinned: a result written under turn A is readable by turn B (same
/// session/branch) and gone for turn C after B's request was answered.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_result_finished_after_its_turn_is_collected_once_by_the_next_turn() {
    use pet_harness::child_results::StoreChildResults;
    use pet_kernel::ports::ChildResultSource;

    let root = temp_root("c2-once");
    let store = open_store(&root);
    seed_turn(&store, "session:parent", "branch:main", "turn:a");
    seed_turn(&store, "session:parent", "branch:main", "turn:b");
    seed_child_row(&store, "turn:a", "session:parent", "task:detached", true);
    seed_result(
        &store,
        "turn:a",
        "task:detached",
        1,
        "the detached child's summary",
    );

    let source = StoreChildResults::new(store.clone());
    // Turn A itself sees it too (same rule for every turn), then marks it read.
    let first = source
        .adopted_for_turn(&scope_of("session:parent", "branch:main", "turn:a"))
        .expect("turn A is offered the result it owns");
    assert!(first.text.contains("task:detached"), "{}", first.text);
    assert!(
        first
            .refs
            .iter()
            .any(|receipt| receipt == "task:detached@1"),
        "the receipt has to be `taskId@resultRevision`: {:?}",
        first.refs
    );

    // A later turn of the same conversation gets it — this is the cross-turn read that was
    // missing: a detached child writes under the turn it was spawned by.
    let second = source
        .adopted_for_turn(&scope_of("session:parent", "branch:main", "turn:b"))
        .expect("turn B is offered the same result");
    assert!(
        second
            .refs
            .iter()
            .any(|receipt| receipt == "task:detached@1"),
        "{:?}",
        second.refs
    );

    // Answered: from here on nobody is offered it again.
    source.accepted(
        &scope_of("session:parent", "branch:main", "turn:b"),
        &second.refs,
    );
    assert!(
        source
            .adopted_for_turn(&scope_of("session:parent", "branch:main", "turn:b"))
            .is_none(),
        "the same taskId@revision must not be offered twice"
    );
    assert!(
        source
            .adopted_for_turn(&scope_of("session:parent", "branch:main", "turn:later"))
            .is_none(),
        "a later turn with nothing new must get an empty block"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_result_is_only_accepted_by_an_answered_request() {
    use pet_harness::child_results::StoreChildResults;
    use pet_kernel::ports::ChildResultSource;

    let root = temp_root("c2-offer");
    let store = open_store(&root);
    seed_turn(&store, "session:parent", "branch:main", "turn:a");
    seed_child_row(&store, "turn:a", "session:parent", "task:child", false);
    seed_result(&store, "turn:a", "task:child", 1, "summary");

    let source = StoreChildResults::new(store.clone());
    let scope = scope_of("session:parent", "branch:main", "turn:a");
    // Offered, request failed, offered again: a failed request taught the model nothing, so the
    // mark is a *post-answer* fact and the block has to come back.
    assert!(source.adopted_for_turn(&scope).is_some());
    assert!(
        source.adopted_for_turn(&scope).is_some(),
        "an unanswered offer must not consume the result"
    );
    let offered = source.adopted_for_turn(&scope).expect("offered");
    source.accepted(&scope, &offered.refs);
    assert!(
        source.adopted_for_turn(&scope).is_none(),
        "answered: consumed"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn results_from_another_session_or_branch_are_never_carried() {
    use pet_harness::child_results::StoreChildResults;
    use pet_kernel::ports::ChildResultSource;

    let root = temp_root("c2-isolation");
    let store = open_store(&root);
    seed_turn(&store, "session:parent", "branch:main", "turn:mine");
    seed_turn(&store, "session:other", "branch:main", "turn:other-session");
    seed_turn(&store, "session:parent", "branch:side", "turn:other-branch");
    seed_child_row(&store, "turn:mine", "session:parent", "task:mine", false);
    seed_result(&store, "turn:mine", "task:mine", 1, "mine");
    seed_child_row(
        &store,
        "turn:other-session",
        "session:other",
        "task:other-session",
        false,
    );
    seed_result(
        &store,
        "turn:other-session",
        "task:other-session",
        1,
        "theirs",
    );
    seed_child_row(
        &store,
        "turn:other-branch",
        "session:parent",
        "task:other-branch",
        false,
    );
    seed_result(
        &store,
        "turn:other-branch",
        "task:other-branch",
        1,
        "sibling",
    );

    let source = StoreChildResults::new(store.clone());
    let block = source
        .adopted_for_turn(&scope_of("session:parent", "branch:main", "turn:next"))
        .expect("this conversation has one result");
    assert!(block.text.contains("task:mine"), "{}", block.text);
    for forbidden in [
        "task:other-session",
        "task:other-branch",
        "theirs",
        "sibling",
    ] {
        assert!(
            !block.text.contains(forbidden),
            "`{forbidden}` leaked across the scope: {}",
            block.text
        );
    }
}

/// A child settling while nobody is running must not start a turn: a result is a fact, not a
/// wake-up. The parent sees it on its next **request** — which only a user (or an authorized
/// goal) starts.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_child_finishing_while_the_parent_is_idle_starts_no_turn() {
    let root = temp_root("c2-idle");
    let store = open_store(&root);
    seed_turn(&store, "session:parent", "branch:main", "turn:old");
    seed_child_row(&store, "turn:old", "session:parent", "task:idle", false);
    let before: i64 = {
        let database = root.join("store").join("harness.sqlite3");
        rusqlite::Connection::open(&database)
            .expect("open")
            .query_row("SELECT COUNT(*) FROM turns", [], |row| row.get(0))
            .expect("count turns")
    };
    // The child settles (its result is recorded, its row moves on) with no turn running.
    store
        .task_set_state(
            "task:idle",
            "settled",
            &pet_kernel::time::now_rfc3339_millis(),
        )
        .expect("settle");
    seed_result(
        &store,
        "turn:old",
        "task:idle",
        1,
        "finished while nobody watched",
    );
    let after: i64 = {
        let database = root.join("store").join("harness.sqlite3");
        rusqlite::Connection::open(&database)
            .expect("open")
            .query_row("SELECT COUNT(*) FROM turns", [], |row| row.get(0))
            .expect("count turns")
    };
    assert_eq!(
        before, after,
        "a finished child must not start a turn of its own"
    );
}

// ---------------------------------------------------------------------------
// ⑦ C2：坐标通知（dynamic tail，只有坐标）
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_dynamic_tail_carries_coordinates_only_never_child_prose() {
    use pet_harness::child_results::StoreChildResults;
    use pet_kernel::ports::PermissionMode;
    use pet_kernel::{AcceptOutcome, DedupKey, Identity};
    use pet_loop::{
        ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
        TurnControl, TurnRequest,
    };
    use pet_permission::PolicyConfig;
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};

    let root = temp_root("c2-tail");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    seed_turn(&store, "session:parent", "branch:main", "turn:mine");
    seed_child_row(&store, "turn:mine", "session:parent", "task:running", true);
    // A body that must never travel: it is what `task.read` is for.
    seed_result(&store, "turn:mine", "task:done", 1, "SECRET-CHILD-BODY");
    seed_child_row(&store, "turn:mine", "session:parent", "task:done", false);
    store
        .task_set_state(
            "task:done",
            "settled",
            &pet_kernel::time::now_rfc3339_millis(),
        )
        .expect("settle");

    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("the parent's answer"),
    ])));
    let mut config = LoopConfig {
        provider_id: provider.script().provider_id.clone(),
        model_id: provider.script().model_id.clone(),
        mode: PermissionMode::Interactive,
        interactive: true,
        ui_available: true,
        ..LoopConfig::default()
    };
    config.budget.max_tokens = None;
    let identity = Identity::new(
        "profile:f3b",
        "instance:f3b",
        1,
        "backend:local-harness",
        "session:parent",
        "branch:main",
    )
    .with_turn("turn:mine");
    let runner = pet_loop::TurnRunner::new(
        store.clone(),
        Arc::clone(&provider) as Arc<dyn pet_kernel::ports::Provider>,
        pet_tools::registry(&workspace),
        PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&workspace), 1)
            .journal_root(&pet_kernel::paths::display_path(&root.join("store"))),
        Arc::new(ProcessVerifier::new()),
        config,
    )
    .with_child_results(Arc::new(StoreChildResults::new(store.clone())));

    let payload = serde_json::json!({"text": "carry what finished"});
    let dedup = DedupKey::from_identity(&identity, "submission:tail");
    let receipt = match store
        .accept_submission(&dedup, &payload, "receipt:tail", None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
    };
    let request = TurnRequest {
        identity: identity.clone(),
        submission_id: "submission:tail".to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: "carry what finished".to_string(),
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
        .expect("the turn runs");

    let sent = provider.last_request().expect("one request went out");
    let system = sent
        .messages
        .first()
        .map(|message| message.text.clone())
        .unwrap_or_default();
    let joined = sent
        .messages
        .iter()
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n---\n");
    assert!(
        joined.contains("## Subtasks in flight (coordinates only)"),
        "no coordinate block reached the request: {joined}"
    );
    assert!(
        joined.contains("task:running") && joined.contains("lastEventSeq"),
        "the block has to name the task and its coordinates: {joined}"
    );
    assert!(
        !system.contains("## Subtasks in flight"),
        "coordinates must never enter the stable prefix (they change every request)"
    );
    // The coordinate block is the message that carries the heading; that one may never carry a
    // child's prose. The **result** block does carry the bounded summary — that is its job — so
    // the assertion is scoped to the coordinates, not to the whole request.
    let coordinates = sent
        .messages
        .iter()
        .find(|message| {
            message
                .text
                .contains("## Subtasks in flight (coordinates only)")
        })
        .map(|message| message.text.clone())
        .unwrap_or_default();
    assert!(
        !coordinates.contains("SECRET-CHILD-BODY"),
        "a child's body must not travel in the coordinates: {coordinates}"
    );
    let result_blocks = sent
        .messages
        .iter()
        .filter(|message| {
            message
                .text
                .contains("Results from the subtasks you spawned")
        })
        .count();
    assert!(
        result_blocks <= 1,
        "the result block travels at most once per request, got {result_blocks}"
    );
    // The settled child is not "in flight": its coordinates are the result block's job.
    let coordinate_line = joined
        .lines()
        .find(|line| line.contains("`task:done`"))
        .unwrap_or_default();
    assert!(
        !coordinate_line.contains("settled"),
        "a finished child does not belong in the in-flight coordinates: {joined}"
    );
}

// ---------------------------------------------------------------------------
// ⑧ C2：goal 的"新事实"要看见新的 task_result
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_new_child_result_counts_as_new_facts_for_the_goal() {
    use pet_harness::goals::fold::{GoalBudget, GoalDecision, GoalRecord, GoalStatus};
    use pet_harness::goals::{goal_facts_digest, AcceptanceSpec, TurnObservation};

    let root = temp_root("c2-goal");
    let store = open_store(&root);
    seed_turn(&store, "session:parent", "branch:main", "turn:mine");
    seed_child_row(&store, "turn:mine", "session:parent", "task:goal", true);
    let identity = pet_kernel::Identity::new(
        "profile:f3b",
        "instance:f3b",
        1,
        "backend:local-harness",
        "session:parent",
        "branch:main",
    )
    .with_turn("turn:mine");

    let before = goal_facts_digest(&store, &identity, "same answer", "sha256:workspace");
    let stable = goal_facts_digest(&store, &identity, "same answer", "sha256:workspace");
    assert_eq!(
        before, stable,
        "with nothing new the digest has to be identical, or every window looks like progress"
    );

    seed_result(&store, "turn:mine", "task:goal", 1, "the child's summary");
    let after = goal_facts_digest(&store, &identity, "same answer", "sha256:workspace");
    assert_ne!(
        before, after,
        "a child result landing in this window is a new fact: {before} == {after}"
    );

    // The decision that follows from it: two identical rounds ask for a replan, and the replay
    // with **no** new facts pauses. A window where a child result arrived must not pause.
    let observation = |turn: &str, facts: &str| TurnObservation {
        turn_id: turn.to_string(),
        attempt: 1,
        workspace_digest: "sha256:workspace".to_string(),
        content_digest: "sha256:workspace".to_string(),
        action_digest: "sha256:same-action".to_string(),
        artifact_digest: "sha256:workspace".to_string(),
        new_facts_digest: facts.to_string(),
        work_requests: 1,
        active_ms: 100,
        waiting_user: false,
        blocked: false,
        model_done: false,
        evidence: Vec::new(),
    };
    let mut goal = GoalRecord::create(
        "goal:facts",
        "ship it",
        "ws:1",
        "config:1",
        AcceptanceSpec {
            mode: pet_harness::goals::acceptance::AcceptanceMode::All,
            judge: pet_harness::goals::acceptance::GoalJudge::Local,
            // A goal needs something a verdict could be checked against; the empty acceptance
            // this fixture used to carry is now refused at creation, and the fold would settle
            // it as "no required criterion" before the repeated-action rule could run.
            criteria: vec![pet_harness::goals::Criterion {
                id: "manual:review".into(),
                statement: "a person reviewed the outcome".into(),
                required: true,
                kind: pet_harness::goals::CriterionKind::Manual,
                evidence: serde_json::json!({}),
                independence: pet_harness::goals::Independence::UserAttested,
            }],
        },
        GoalBudget {
            max_continuations: Some(20),
            max_work_requests: Some(20),
            max_active_ms: Some(600_000),
            ..GoalBudget::default()
        },
        true,
    )
    .expect("goal");
    goal.finish_turn(observation("turn:1", &before))
        .expect("first");
    goal.finish_turn(observation("turn:2", &after))
        .expect("second");
    assert_eq!(
        goal.last_decision,
        GoalDecision::Replan,
        "two different windows with the same action ask for a replanning turn"
    );
    // The replanning turn learns nothing new ⇒ Pause (this is the old, correct behaviour).
    goal.finish_turn(observation("turn:3", &after))
        .expect("third");
    assert_eq!(goal.last_decision, GoalDecision::Pause, "{goal:?}");
    assert_eq!(goal.status, GoalStatus::Paused);
    let _ = after;
}

// ---------------------------------------------------------------------------
// ⑨ 结算的耐久写：只有写下去了，才允许发布终态
// ---------------------------------------------------------------------------

/// Waits until this child's settlement attempt has been made.
///
/// The service can only say that in two ways: the record is written (its phase became terminal)
/// or the write was refused and it reports why ([`TaskService::settlement_failure`]). Both are
/// facts it publishes about itself; neither is a guessed delay.
async fn wait_settle_attempt(service: &Arc<TaskService>, task_id: &str) {
    let deadline = Instant::now() + Duration::from_secs(10);
    loop {
        let terminal = service
            .child(task_id)
            .map(|child| child.phase.is_terminal())
            .unwrap_or(true);
        if terminal || service.settlement_failure(task_id).is_some() {
            return;
        }
        assert!(
            Instant::now() < deadline,
            "task {task_id} never attempted its settlement: {:?}",
            service.child(task_id).map(|child| child.phase)
        );
        tokio::time::sleep(Duration::from_millis(2)).await;
    }
}

/// The state column's write is refused by the store itself — the same injection the
/// startup-recovery test uses, and exactly the write a settlement has to make.
fn refuse_settle_writes(root: &Path) -> rusqlite::Connection {
    let database = pet_store::schema::db_path(&root.join("store"));
    let raw = rusqlite::Connection::open(&database).expect("raw connection");
    raw.execute_batch(
        "CREATE TRIGGER refuse_task_settle BEFORE UPDATE OF state ON task_children \
         BEGIN SELECT RAISE(ABORT, 'settle refused for this test'); END;",
    )
    .expect("the fault is injected");
    raw
}

/// A settlement the store refused must leave the child **retryable**, never terminal.
///
/// The blocking finding (Astra): `settle` published the terminal phase, the result, the history
/// line, the budget refund and the liveness release, and only *then* wrote `task_settle_run`,
/// printing the refusal to stderr and carrying on. The result was a memory that said `settled`
/// over a row that still said `running`, a parent that could read a result nobody had written
/// down, and a released liveness claim that let a recovery pass call a live child `unknown`.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_refused_settle_write_leaves_the_child_retryable_and_keeps_its_liveness() {
    let root = temp_root("settle-refused");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, gate) = service_with(&root, &store, 2, 32);
    let parent = ParentScope::turn("turn:refused", "session:parent", root.join("workspace"), 32);
    let child = service
        .spawn(&parent, request("写不下的一胎", false, Some("executor")))
        .await
        .expect("spawn");
    wait_phase(&service, &child.task_id, ChildPhase::Running).await;
    assert_eq!(
        service
            .ledger("turn:refused")
            .expect("ledger")
            .child_reserved(&child.task_id),
        2,
        "the spawn's reservation is the thing a settlement gives back"
    );

    let raw = refuse_settle_writes(&root);

    gate.release("写不下的一胎").await;
    wait_settle_attempt(&service, &child.task_id).await;

    let failure = service.settlement_failure(&child.task_id);
    assert!(
        failure
            .as_deref()
            .unwrap_or_default()
            .contains("settle refused for this test"),
        "the store's own refusal has to be what the service reports: {failure:?}"
    );
    assert_eq!(
        service.child(&child.task_id).map(|child| child.phase),
        Some(ChildPhase::Running),
        "a settlement nobody could write down must not be published as terminal: {:?}",
        service.settlement_failure(&child.task_id)
    );
    assert!(
        service.read(&child.task_id).is_none(),
        "no result may be handed to the parent before it is durable"
    );
    assert!(
        service
            .events("turn:refused")
            .iter()
            .all(|event| event.kind != TaskEventKind::Result),
        "no result line may enter the history before the row it names: {:?}",
        service.events("turn:refused")
    );
    assert!(
        store.task_live_ids().iter().any(|id| id == &child.task_id),
        "the liveness claim is the one fact a recovery pass must not settle: {:?}",
        store.task_live_ids()
    );
    assert_eq!(
        service
            .ledger("turn:refused")
            .expect("ledger")
            .child_reserved(&child.task_id),
        2,
        "the reservation goes back with the record, not before it"
    );
    assert_eq!(
        durable_row(&store, "turn:refused", &child.task_id).state,
        "running",
        "the refused transaction left the row exactly as it found it"
    );
    assert!(
        store
            .task_results("turn:refused")
            .expect("results")
            .is_empty(),
        "nothing was written, so nothing may be read back"
    );

    // The fault is the only reason the record is missing. With it gone the very same service
    // writes the settlement it already decided — and only then publishes it.
    raw.execute_batch("DROP TRIGGER refuse_task_settle")
        .expect("the fault is removed");
    drop(raw);

    let report = service.cancel_parent("turn:refused").await;
    assert!(service.settlement_failure(&child.task_id).is_none());
    assert_eq!(
        report.settled, 1,
        "the retried settlement is terminal: {report:?}"
    );
    assert_eq!(report.results_drained, 1, "{report:?}");
    assert_eq!(
        report.released_requests, 0,
        "the reservation came back through the settlement; the pool's sweep had nothing left: {report:?}"
    );
    assert!(report.quiescent, "{report:?}");

    let child_state = service
        .child(&child.task_id)
        .expect("the slot is still held");
    assert_eq!(child_state.phase, ChildPhase::Settled);
    let result = service.read(&child.task_id).expect("the published result");
    assert_eq!(
        result.kind,
        ResultKind::Committed,
        "the retry writes the outcome it decided: a stop arriving afterwards must not rewrite a \
         committed run as cancelled"
    );
    let lines: Vec<_> = service
        .events("turn:refused")
        .into_iter()
        .filter(|event| event.kind == TaskEventKind::Result && event.task_id == child.task_id)
        .collect();
    assert_eq!(
        lines.len(),
        1,
        "one settlement publishes one line: {lines:?}"
    );
    assert_eq!(lines[0].note.as_deref(), Some("committed"));
    assert_eq!(
        durable_row(&store, "turn:refused", &child.task_id).state,
        "settled"
    );
    let rows = store.task_results("turn:refused").expect("results");
    assert_eq!(rows.len(), 1, "{rows:?}");
    assert_eq!(rows[0].kind, "committed");
    assert_eq!(rows[0].result_revision, 1);
    assert!(
        !store.task_live_ids().iter().any(|id| id == &child.task_id),
        "the liveness claim is released with the record, not before it: {:?}",
        store.task_live_ids()
    );
}

/// A settlement whose run moved on is a `Conflict`: nothing was written, so nothing may be
/// published either — and the same retry path writes it once the row is that run again.
///
/// This is the second half of the same defect. A conflict is not an error the store shrugs at:
/// the row the settlement was describing belongs to a different run now, so a terminal phase
/// published over it would be this process telling a story the record contradicts.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_settlement_whose_run_moved_on_is_a_conflict_and_stays_retryable() {
    let root = temp_root("settle-conflict");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, gate) = service_with(&root, &store, 2, 32);
    let parent = ParentScope::turn(
        "turn:conflict",
        "session:parent",
        root.join("workspace"),
        32,
    );
    let child = service
        .spawn(&parent, request("换了一代的一胎", false, Some("executor")))
        .await
        .expect("spawn");
    wait_phase(&service, &child.task_id, ChildPhase::Running).await;
    assert_eq!(
        store.task_generation(&child.task_id).expect("generation"),
        Some(1),
        "a spawn is run 1"
    );

    // The one thing the settlement's guard reads: this row is somebody else's run now, so the
    // write must be refused rather than closing a run it did not read.
    {
        let database = pet_store::schema::db_path(&root.join("store"));
        let raw = rusqlite::Connection::open(&database).expect("raw connection");
        raw.execute(
            "UPDATE task_children SET run_generation = 2 WHERE task_id = ?1",
            rusqlite::params![child.task_id],
        )
        .expect("the row moves to run 2");
    }

    gate.release("换了一代的一胎").await;
    wait_settle_attempt(&service, &child.task_id).await;

    let failure = service.settlement_failure(&child.task_id);
    assert!(
        failure.as_deref().unwrap_or_default().contains("run"),
        "the conflict has to be visible as what it is: {failure:?}"
    );
    assert_eq!(
        service.child(&child.task_id).map(|child| child.phase),
        Some(ChildPhase::Running),
        "a conflict wrote nothing, so it may publish nothing"
    );
    assert!(
        service
            .events("turn:conflict")
            .iter()
            .all(|event| event.kind != TaskEventKind::Result),
        "no result line without the row it names"
    );
    assert_eq!(
        service
            .ledger("turn:conflict")
            .expect("ledger")
            .child_reserved(&child.task_id),
        2,
        "a conflict is not a settlement: the reservation stays"
    );
    assert!(
        store.task_live_ids().iter().any(|id| id == &child.task_id),
        "the child is still this process' live work"
    );
    assert_eq!(
        durable_row(&store, "turn:conflict", &child.task_id).state,
        "running",
        "the conflicting transaction rolled back"
    );

    // Put the row back to the run the settlement proved, and the retry writes it: the service
    // holds a pending settlement, and the only thing missing was a row that agrees.
    {
        let database = pet_store::schema::db_path(&root.join("store"));
        let raw = rusqlite::Connection::open(&database).expect("raw connection");
        raw.execute(
            "UPDATE task_children SET run_generation = 1 WHERE task_id = ?1",
            rusqlite::params![child.task_id],
        )
        .expect("the row is run 1 again");
    }
    tokio::time::sleep(Duration::from_millis(300)).await;
    assert_eq!(
        service.child(&child.task_id).map(|child| child.phase),
        Some(ChildPhase::Running),
        "a generation conflict stops automatic retries instead of spinning on the same record"
    );
    assert!(
        store
            .task_results("turn:conflict")
            .expect("results")
            .is_empty(),
        "nothing may be published automatically after the background retry stopped"
    );
    let report = service.cancel_parent("turn:conflict").await;
    assert!(service.settlement_failure(&child.task_id).is_none());
    assert_eq!(report.settled, 1, "{report:?}");
    assert_eq!(
        service.read(&child.task_id).map(|result| result.kind),
        Some(ResultKind::Committed),
        "the retried settlement is the one that was decided, not a new story"
    );
    assert_eq!(
        durable_row(&store, "turn:conflict", &child.task_id).state,
        "settled"
    );
    let rows = store.task_results("turn:conflict").expect("results");
    assert_eq!(rows.len(), 1, "{rows:?}");
    assert_eq!(rows[0].kind, "committed");
}

/// A cancel that cannot write its settlements must not hand the reservations back.
///
/// Astra (remaining): `cancel_parent` settled the abandoned children and then swept the pool with
/// `release_all()`, so a settlement the store **refused** still ended with its reservation
/// refunded — the pool said those requests were free while the row still said `running` and the
/// liveness claim was still held. The reservation is what keeps the child on this turn's books,
/// and it is the only number the audit row will ever show for it: it comes back with the record,
/// or not at all. What cannot be written stays a pending settlement, and a pending settlement can
/// be retried explicitly after the cancel — the same record, never a new decision.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_cancel_that_cannot_write_its_settlement_keeps_the_reservation_and_stays_retryable() {
    let root = temp_root("cancel-refused");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, gate) = service_with(&root, &store, 2, 32);
    let parent = ParentScope::turn(
        "turn:cancel-refused",
        "session:parent",
        root.join("workspace"),
        32,
    );
    let child = service
        .spawn(&parent, request("写不下去就停", false, Some("executor")))
        .await
        .expect("spawn");
    wait_phase(&service, &child.task_id, ChildPhase::Running).await;
    assert_eq!(
        service
            .ledger("turn:cancel-refused")
            .expect("ledger")
            .child_reserved(&child.task_id),
        2,
        "the spawn's reservation is the thing a settlement gives back"
    );

    // The child finishes, and its settlement cannot be written down.
    let raw = refuse_settle_writes(&root);
    gate.release("写不下去就停").await;
    wait_settle_attempt(&service, &child.task_id).await;
    assert!(
        service.settlement_failure(&child.task_id).is_some(),
        "the store refused the settlement, so the child is not terminal"
    );

    let report = service.cancel_parent("turn:cancel-refused").await;
    assert_eq!(report.settled, 0, "写不下去的结算不是终态：{report:?}");
    assert_eq!(
        report.released_requests, 0,
        "没有结算被写下去，cancel 就不许先把预留退掉：{report:?}"
    );
    assert!(!report.quiescent, "{report:?}");
    assert_eq!(
        service
            .ledger("turn:cancel-refused")
            .expect("ledger")
            .child_reserved(&child.task_id),
        2,
        "预留跟着记录走：记录没写下去，预留就得留着"
    );
    assert!(
        store.task_live_ids().iter().any(|id| id == &child.task_id),
        "liveness 也跟着记录走：cancel 不许提前放掉它 {:?}",
        store.task_live_ids()
    );
    assert_eq!(
        durable_row(&store, "turn:cancel-refused", &child.task_id).state,
        "running",
        "cancel 不许替 store 把行写成终态"
    );
    assert!(
        service.read(&child.task_id).is_none(),
        "行没写下去，就没有结果可以交给父回合"
    );

    // The store answers again. The retry that runs after a cancel writes the settlement the
    // service already decided — not one re-decided from the cancel token — and only then do the
    // reservation and the liveness claim come back.
    raw.execute_batch("DROP TRIGGER refuse_task_settle")
        .expect("the fault is removed");
    drop(raw);
    assert_eq!(
        service.retry_pending_settlements("turn:cancel-refused"),
        1,
        "parent cancel 之后，pending settlement 必须还能显式重试"
    );
    assert!(service.settlement_failure(&child.task_id).is_none());
    assert_eq!(
        service.child(&child.task_id).map(|child| child.phase),
        Some(ChildPhase::Settled)
    );
    assert_eq!(
        service.read(&child.task_id).map(|result| result.kind),
        Some(ResultKind::Committed),
        "重试写的是已经决定的那一份：cancel 不许把它改写成 cancelled"
    );
    assert_eq!(
        service
            .ledger("turn:cancel-refused")
            .expect("ledger")
            .child_reserved(&child.task_id),
        0,
        "记录写下去了，预留才回来"
    );
    assert!(
        !store.task_live_ids().iter().any(|id| id == &child.task_id),
        "记录写下去了，liveness 才放开：{:?}",
        store.task_live_ids()
    );
    assert_eq!(
        durable_row(&store, "turn:cancel-refused", &child.task_id).state,
        "settled"
    );
    let rows = store.task_results("turn:cancel-refused").expect("results");
    assert_eq!(rows.len(), 1, "一份结算只写一条结果：{rows:?}");
    assert_eq!(
        rows[0].result_revision, 1,
        "重试不重算代次：它写的还是原来那一次运行 {rows:?}"
    );
    assert_eq!(rows[0].kind, "committed");
    let lines = service
        .events("turn:cancel-refused")
        .into_iter()
        .filter(|event| event.kind == TaskEventKind::Result && event.task_id == child.task_id)
        .count();
    assert_eq!(lines, 1, "一份结算只写一行历史");
}

/// One detached child must not carry its plain sibling past the parent's end.
///
/// §14.6 acceptance 1 asks for the **contrast**: detached continues, everything else keeps the
/// old `CancelRemaining`. Choosing the policy per turn (any detached → continue all) leaked the
/// plain child: it kept a slot and the pool with nobody left to collect its result.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_parent_finish_cancels_a_plain_child_beside_a_running_detached_one() {
    let root = temp_root("finish-mixed");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, gate) = service_with(&root, &store, 2, 32);
    let parent = ParentScope::turn("turn:mixed", "session:parent", root.join("workspace"), 32);
    let detached = service
        .spawn(&parent, request("后台一胎", true, Some("executor")))
        .await
        .expect("spawn");
    wait_phase(&service, &detached.task_id, ChildPhase::Running).await;
    let plain = service
        .spawn(&parent, request("普通一胎", false, Some("executor")))
        .await
        .expect("spawn");
    wait_phase(&service, &plain.task_id, ChildPhase::Running).await;

    let finish = service.finish_after_terminal("turn:mixed").await;
    assert_eq!(
        finish.cancelled,
        vec![plain.task_id.clone()],
        "the plain child is what the parent's end still cancels: {finish:?}"
    );
    assert_eq!(
        finish.continued,
        vec![detached.task_id.clone()],
        "only the detached child may continue: {finish:?}"
    );

    wait_row_state(&store, "turn:mixed", &plain.task_id, "settled").await;
    let plain_child = service.child(&plain.task_id).expect("the plain child");
    assert_eq!(
        plain_child.result.expect("a result").kind,
        ResultKind::Cancelled,
        "a plain child must not keep running after its parent ended"
    );
    assert_eq!(
        durable_row(&store, "turn:mixed", &detached.task_id).state,
        "running",
        "the detached sibling is still running: that is the contrast"
    );
    gate.release("后台一胎").await;
}

/// A child that ended at its deadline is resumable: the new run gets its own cancel token and
/// its own wall clock, while the request pool stays the same account.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_deadline_ended_child_resumes_with_a_fresh_token_and_clock() {
    let root = temp_root("resume-after-deadline");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, gate) = service_with(&root, &store, 2, 32);
    let parent = ParentScope::turn("turn:resume", "session:parent", root.join("workspace"), 32);
    let mut first = request("第一轮", false, Some("executor"));
    first.deadline_ms = Some(1_000);
    let receipt = service.spawn(&parent, first).await.expect("spawn");
    wait_row_state(&store, "turn:resume", &receipt.task_id, "settled").await;
    let ended = service.child(&receipt.task_id).expect("child");
    let result = ended.result.expect("result");
    assert_eq!(result.kind, ResultKind::Failed, "{result:?}");
    assert!(
        result.summary.contains("1000 ms"),
        "the first run failed at its stated deadline: {}",
        result.summary
    );

    let resumed = service
        .resume_child("turn:resume", "session:parent", &receipt.task_id, "第二轮")
        .await
        .expect("a deadline-ended child is resumable");
    assert_eq!(resumed.status, "running", "{resumed:?}");

    // A fresh 1 s budget starts with the new run. The previous run's token would cancel this
    // immediately, and its tool-clock trip would refuse the first call.
    tokio::time::sleep(Duration::from_millis(600)).await;
    assert_eq!(
        service.child(&receipt.task_id).expect("child").phase,
        ChildPhase::Running,
        "the resumed run is not cancelled by the previous run's token or deadline"
    );
    gate.release("第二轮").await;
    wait_row_state(&store, "turn:resume", &receipt.task_id, "settled").await;
    let finished = service.child(&receipt.task_id).expect("child");
    assert_eq!(
        finished.result.expect("result").kind,
        ResultKind::Committed,
        "the resumed run did its own work"
    );
    assert_eq!(gate.runs(), 2, "two runs, one child");
}

/// The durable row carries the bounds the child was resolved under, so a history read after
/// the live slot is gone answers the same numbers instead of "0 = unlimited".
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_durable_child_carries_the_bounds_it_was_resolved_under() {
    let root = temp_root("durable-bounds");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, _gate) = service_with(&root, &store, 2, 32);
    let parent = ParentScope::turn("turn:bounds", "session:parent", root.join("workspace"), 32);
    let mut ask = request("带上限", false, Some("executor"));
    ask.budget = TaskBudget::requests(2).with_wall_clock_ms(7_000);
    let receipt = service.spawn(&parent, ask).await.expect("spawn");
    assert_eq!(receipt.wall_clock_ms, 7_000);

    let row = durable_row(&store, "turn:bounds", &receipt.task_id);
    assert_eq!(
        row.wall_clock_ms,
        Some(7_000),
        "the resolved wall clock is a durable fact"
    );
    assert_eq!(
        row.tool_time_ms,
        Some(0),
        "0 here means 'no cumulative total', and it is a recorded zero"
    );

    let view = pet_harness::tasks::durable_child(
        &store,
        &pet_harness::tasks::DurableParent {
            turn_id: "turn:bounds",
            session_id: "session:parent",
        },
        &receipt.task_id,
    )
    .expect("the record answers")
    .expect("the child is recorded");
    assert_eq!(view["timeLimitsKnown"], json!(true));
    assert_eq!(view["wallClockMs"], json!(7_000));
    assert_eq!(view["wallClockUnlimited"], json!(false));
    assert_eq!(view["toolTimeMs"], json!(0));
    assert_eq!(view["toolTimeUnlimited"], json!(true));
}

/// A resume that cannot be admitted must not answer `queued` and must not leave a queued ghost.
///
/// The parent pool is empty (A holds both requests), so admission cannot reserve. Before the
/// fix the resume advanced nothing: `resume_child` said `queued`, the child stayed `Queued` and
/// was no longer in the queue, and every retry of the settlement hit the previous run's
/// `settled` row at the previous generation.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_resume_with_no_pool_room_settles_the_new_run_instead_of_claiming_queued() {
    let root = temp_root("resume-no-pool");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, gate) = service_with(&root, &store, 2, 2);
    let parent = ParentScope::turn("turn:no-pool", "session:parent", root.join("workspace"), 2);

    let b = service
        .spawn(&parent, request("先跑一轮", false, Some("executor")))
        .await
        .expect("spawn b");
    wait_started(&gate, 1).await;
    gate.release("先跑一轮").await;
    wait_row_state(&store, "turn:no-pool", &b.task_id, "settled").await;

    // A takes the whole pool (2 of 2) and keeps its slot.
    let a = service
        .spawn(&parent, request("占满池", false, Some("executor")))
        .await
        .expect("spawn a");
    wait_started(&gate, 2).await;
    assert_eq!(
        service.ledger("turn:no-pool").expect("ledger").available(),
        Some(0),
        "the pool is the reason the resume cannot start"
    );

    let refused = service
        .resume_child("turn:no-pool", "session:parent", &b.task_id, "再来一轮")
        .await;
    assert!(
        refused.is_err(),
        "a resume that cannot start must be a refusal, not `queued`: {refused:?}"
    );
    let child = service.child(&b.task_id).expect("b");
    assert_eq!(
        child.phase,
        ChildPhase::Settled,
        "the abandoned run is settled, not a queued ghost: {child:?}"
    );
    let summary = child.result.expect("a result").summary;
    assert!(
        summary.contains("could not start"),
        "the settlement says why it never started: {summary}"
    );
    let tree = service.tree("turn:no-pool");
    assert!(
        tree["children"]
            .as_array()
            .expect("children")
            .iter()
            .all(|child| child["phase"] != "queued"),
        "no child may sit in a queue that will never be read: {tree}"
    );
    let row = durable_row(&store, "turn:no-pool", &b.task_id);
    assert_eq!(row.state, "settled");
    assert_eq!(
        store.task_generation(&b.task_id).expect("generation"),
        Some(2),
        "the abandoned run owns its own generation; the previous run's number is not reused"
    );

    gate.release("占满池").await;
    wait_row_state(&store, "turn:no-pool", &a.task_id, "settled").await;
    let end = service.end_turn("turn:no-pool");
    assert!(
        !end.kept,
        "nothing is live after both settled, so the pool is reclaimed: {end:?}"
    );
    assert_eq!(end.live_children, 0);
}

/// A queued resume cancelled before admission settles **this** run, as a cancellation.
///
/// The previous run ended at its deadline, so the old slot token carries `task deadline`. Before
/// the fix the cancellation settled against the previous `settled` row at the previous
/// generation: the write conflicted, the slot stayed `Queued` outside the queue, and the pending
/// settlement held the parent. It also read the old token's reason, so even a successful write
/// would have said "failed: task deadline" about a run that never started.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_queued_resume_cancelled_before_admission_is_this_runs_cancellation() {
    let root = temp_root("resume-queued-cancel");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, gate) = service_with(&root, &store, 1, 8);
    let parent = ParentScope::turn(
        "turn:queued-cancel",
        "session:parent",
        root.join("workspace"),
        8,
    );

    let mut first = request("超时一轮", false, Some("executor"));
    first.deadline_ms = Some(1_000);
    let b = service.spawn(&parent, first).await.expect("spawn b");
    wait_row_state(&store, "turn:queued-cancel", &b.task_id, "settled").await;
    assert_eq!(
        service
            .child(&b.task_id)
            .expect("b")
            .result
            .expect("result")
            .kind,
        ResultKind::Failed,
        "the first run ended at its deadline"
    );

    // A holds the only slot, so the resume is honestly queued.
    let a = service
        .spawn(&parent, request("占住槽", false, Some("executor")))
        .await
        .expect("spawn a");
    wait_started(&gate, 2).await;
    let resumed = service
        .resume_child(
            "turn:queued-cancel",
            "session:parent",
            &b.task_id,
            "排队再来",
        )
        .await
        .expect("a queued resume is accepted");
    assert_eq!(resumed.status, "queued");

    assert!(service.cancel(&b.task_id), "the queued resume is stoppable");
    let child = service.child(&b.task_id).expect("b");
    assert_eq!(
        child.phase,
        ChildPhase::Settled,
        "a cancelled queued resume settles; it is not left `Queued`: {child:?}"
    );
    let result = child.result.expect("a result");
    assert_eq!(
        result.kind,
        ResultKind::Cancelled,
        "the stop is a cancellation, not the previous run's deadline: {result:?}"
    );
    assert!(
        !result.summary.contains("task deadline"),
        "a run that never started cannot have hit its deadline: {}",
        result.summary
    );
    let row = durable_row(&store, "turn:queued-cancel", &b.task_id);
    assert_eq!(row.state, "settled");
    assert_eq!(
        store.task_generation(&b.task_id).expect("generation"),
        Some(2),
        "the queued run was admitted at a new generation before it waited"
    );
    let tree = service.tree("turn:queued-cancel");
    assert!(
        tree["children"]
            .as_array()
            .expect("children")
            .iter()
            .all(|child| child["phase"] != "queued"),
        "the cancelled resume is not left in the tree as queued: {tree}"
    );

    gate.release("占住槽").await;
    wait_row_state(&store, "turn:queued-cancel", &a.task_id, "settled").await;
    let end = service.end_turn("turn:queued-cancel");
    assert!(!end.kept, "nothing is live after both settled: {end:?}");
}

// ---------------------------------------------------------------------------
// ⑨ P1-A：父交付的等待与合并从同一份子状态派生
// ---------------------------------------------------------------------------

struct DeliveryFixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    service: Arc<TaskService>,
    gate: Arc<HeldRunner>,
}

fn delivery_fixture(label: &str, write: Option<&str>) -> DeliveryFixture {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let gate = match write {
        Some(path) => HeldRunner::writing(path),
        None => HeldRunner::new(),
    };
    let as_runner: Arc<dyn ChildRunner> = Arc::clone(&gate) as Arc<dyn ChildRunner>;
    let service = TaskService::new(TaskConfig::new(4), as_runner, root.join("tasks"))
        .with_store(store.clone());
    DeliveryFixture {
        root,
        workspace,
        store,
        service,
        gate,
    }
}

fn parent_spawn_tool_call(
    task: &str,
    workspace_mode: &str,
    detach: bool,
) -> pet_providers::ScriptedToolCall {
    pet_providers::ScriptedToolCall {
        name: "task.spawn".to_string(),
        arguments: json!({
            "task": task,
            "workspaceMode": workspace_mode,
            "detach": detach,
            "budget": {"modelRequests": 2},
        }),
        delay_ms: None,
    }
}

fn parent_tool_registry(fixture: &DeliveryFixture) -> pet_kernel::ports::ToolRegistry {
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
    fixture: &DeliveryFixture,
    provider: Arc<pet_providers::ScriptedProvider>,
    session: &str,
    branch: &str,
    turn: &str,
    submission: &str,
    text: &str,
) -> pet_loop::TurnReport {
    use pet_harness::child_results::StoreChildResults;
    use pet_kernel::ports::PermissionMode;
    use pet_kernel::{AcceptOutcome, DedupKey, Identity};
    use pet_loop::{
        ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
        TurnControl, TurnRequest,
    };
    use pet_permission::PolicyConfig;

    let identity = Identity::new(
        "profile:f3b",
        "instance:f3b",
        1,
        "backend:local-harness",
        session,
        branch,
    )
    .with_turn(turn);
    fixture
        .store
        .record_turn_start(&identity, turn, Some(submission))
        .expect("turn recorded");
    let mut config = LoopConfig {
        provider_id: provider.script().provider_id.clone(),
        model_id: provider.script().model_id.clone(),
        mode: PermissionMode::Interactive,
        interactive: true,
        ui_available: true,
        ..LoopConfig::default()
    };
    config.budget.max_tokens = None;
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
    .with_child_results(Arc::new(StoreChildResults::new(fixture.store.clone())));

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

fn joined_requests(provider: &pet_providers::ScriptedProvider) -> String {
    provider
        .requests()
        .iter()
        .flat_map(|request| request.messages.iter().map(|message| message.text.clone()))
        .collect::<Vec<_>>()
        .join("\n---\n")
}

fn turn_terminal_event(store: &Store, turn: &str) -> Option<String> {
    store
        .turn(turn)
        .expect("turn readable")
        .expect("turn row")
        .terminal_event_id
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_parent_turn_delivers_while_a_read_only_detached_child_is_held() {
    use pet_kernel::event::TerminalState;
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};

    let fixture = delivery_fixture("delivery-readonly", None);
    let turn = "turn:delivery-readonly";
    fixture
        .service
        .begin_turn(turn, fixture.workspace.clone(), Some(32))
        .expect("the parent ledger");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![parent_spawn_tool_call("后台只读", "read_only", true)]),
        ScriptedTurn::text("the parent answered while its detached read-only child was held"),
    ])));

    let report = run_parent_turn(
        &fixture,
        Arc::clone(&provider),
        "session:parent",
        "branch:main",
        turn,
        "submission:delivery-readonly",
        "spawn a detached read-only child and deliver",
    )
    .await;
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "a running detached child must not fail the parent delivery: {:?}",
        report.reason_codes
    );
    let rows = fixture.store.task_children(turn).expect("children");
    assert_eq!(rows.len(), 1, "{rows:?}");
    let child = &rows[0];
    assert!(child.detached, "{child:?}");
    assert_eq!(child.workspace_mode, "read_only", "{child:?}");
    assert_eq!(
        child.state, "running",
        "the barrier keeps it active: {child:?}"
    );
    let terminal_before = turn_terminal_event(&fixture.store, turn);

    let finish = fixture.service.finish_after_terminal(turn).await;
    assert!(finish.cancelled.is_empty(), "{finish:?}");
    assert_eq!(finish.continued, vec![child.task_id.clone()], "{finish:?}");
    let end = fixture.service.end_turn(turn);
    assert!(
        end.kept,
        "the detached child still needs the turn's pool: {end:?}"
    );

    fixture.gate.release("后台只读").await;
    wait_row_state(&fixture.store, turn, &child.task_id, "settled").await;
    assert_eq!(
        turn_terminal_event(&fixture.store, turn),
        terminal_before,
        "a late detached result must not rewrite the delivered terminal"
    );

    let next_provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("the next turn reads the receipt"),
    ])));
    run_parent_turn(
        &fixture,
        Arc::clone(&next_provider),
        "session:parent",
        "branch:main",
        "turn:delivery-readonly-next",
        "submission:delivery-readonly-next",
        "what finished?",
    )
    .await;
    let sent = joined_requests(&next_provider);
    assert!(
        sent.contains("Results from the subtasks you spawned"),
        "the late result travels as an existing cross-turn receipt: {sent}"
    );
    assert!(sent.contains(&child.task_id), "{sent}");
    assert!(
        sent.contains("child finished after it was released"),
        "{sent}"
    );
    assert_eq!(
        turn_terminal_event(&fixture.store, turn),
        terminal_before,
        "collecting the receipt on a later turn leaves the delivered terminal alone"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_parent_turn_delivers_while_a_write_detached_child_is_held_and_its_late_result_only_reaches_the_next_turn(
) {
    use pet_kernel::event::TerminalState;
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};

    let fixture = delivery_fixture("delivery-write-detached", Some("detached.txt"));
    let turn = "turn:delivery-write-detached";
    fixture
        .service
        .begin_turn(turn, fixture.workspace.clone(), Some(32))
        .expect("the parent ledger");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![parent_spawn_tool_call(
            "后台写入",
            "isolated_write",
            true,
        )]),
        ScriptedTurn::text("the parent answered while its detached write child was held"),
    ])));

    let report = run_parent_turn(
        &fixture,
        Arc::clone(&provider),
        "session:parent",
        "branch:main",
        turn,
        "submission:delivery-write-detached",
        "spawn a detached write child and deliver",
    )
    .await;
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "a running detached write child must not fail the parent delivery: {:?}",
        report.reason_codes
    );
    let rows = fixture.store.task_children(turn).expect("children");
    assert_eq!(rows.len(), 1, "{rows:?}");
    let child = &rows[0];
    assert!(child.detached, "{child:?}");
    assert_eq!(child.workspace_mode, "isolated_write", "{child:?}");
    assert_eq!(child.state, "running", "{child:?}");
    assert!(
        !fixture.workspace.join("detached.txt").exists(),
        "nothing from a still-running detached child may be merged at delivery"
    );
    let terminal_before = turn_terminal_event(&fixture.store, turn);

    let finish = fixture.service.finish_after_terminal(turn).await;
    assert_eq!(finish.continued, vec![child.task_id.clone()], "{finish:?}");
    let end = fixture.service.end_turn(turn);
    assert!(end.kept, "{end:?}");

    fixture.gate.release("后台写入").await;
    wait_row_state(&fixture.store, turn, &child.task_id, "settled").await;
    assert!(
        !fixture.workspace.join("detached.txt").exists(),
        "the late detached write stays in its own snapshot; no retroactive merge"
    );
    let results = fixture.store.task_results(turn).expect("results");
    let result = results
        .iter()
        .find(|row| row.task_id == child.task_id)
        .expect("the detached child's durable result");
    assert_eq!(result.kind, "committed", "{result:?}");
    assert!(
        result.changed_paths.contains("detached.txt"),
        "the result really carries the write it made: {result:?}"
    );
    assert!(
        result.consumed_at.is_none(),
        "a late result is not consumed by the delivered turn: {result:?}"
    );
    assert_eq!(
        turn_terminal_event(&fixture.store, turn),
        terminal_before,
        "a late detached result must not rewrite the delivered terminal"
    );

    let next_provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("the next turn reads the receipt"),
    ])));
    run_parent_turn(
        &fixture,
        Arc::clone(&next_provider),
        "session:parent",
        "branch:main",
        "turn:delivery-write-detached-next",
        "submission:delivery-write-detached-next",
        "what finished?",
    )
    .await;
    let sent = joined_requests(&next_provider);
    assert!(
        sent.contains("Results from the subtasks you spawned"),
        "{sent}"
    );
    assert!(sent.contains(&child.task_id), "{sent}");
    assert!(
        sent.contains("merged into the workspace: no"),
        "the receipt says the late write was not merged: {sent}"
    );
    assert!(
        !fixture.workspace.join("detached.txt").exists(),
        "collecting the receipt does not merge the late write either"
    );
    assert_eq!(
        turn_terminal_event(&fixture.store, turn),
        terminal_before,
        "collecting the receipt on a later turn leaves the delivered terminal alone"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_parent_turn_merges_a_settled_plain_write_child_while_a_detached_sibling_is_held() {
    use pet_kernel::event::TerminalState;
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};

    let fixture = delivery_fixture("delivery-mixed", Some("result.txt"));
    let turn = "turn:delivery-mixed";
    fixture
        .service
        .begin_turn(turn, fixture.workspace.clone(), Some(32))
        .expect("the parent ledger");
    let release_plain = {
        let gate = Arc::clone(&fixture.gate);
        tokio::spawn(async move { gate.release("普通写一胎").await })
    };
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![
            parent_spawn_tool_call("普通写一胎", "isolated_write", false),
            parent_spawn_tool_call("后台写一胎", "isolated_write", true),
        ]),
        ScriptedTurn::text("first answer"),
        ScriptedTurn::text("second answer after the plain child's receipt"),
    ])));

    let report = run_parent_turn(
        &fixture,
        Arc::clone(&provider),
        "session:parent",
        "branch:main",
        turn,
        "submission:delivery-mixed",
        "spawn one plain writer and one detached writer, then deliver",
    )
    .await;
    release_plain.await.expect("the plain child was released");
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "the held detached sibling must not fail a delivery that merges the plain child: {:?}",
        report.reason_codes
    );
    let rows = fixture.store.task_children(turn).expect("children");
    assert_eq!(rows.len(), 2, "{rows:?}");
    let plain = rows
        .iter()
        .find(|row| !row.detached)
        .expect("the plain child");
    let detached = rows
        .iter()
        .find(|row| row.detached)
        .expect("the detached child");
    assert_eq!(plain.state, "settled", "{plain:?}");
    assert_eq!(detached.state, "running", "{detached:?}");
    assert_eq!(
        std::fs::read_to_string(fixture.workspace.join("result.txt")).expect("plain merged"),
        "written by 普通写一胎\n",
        "the settled plain write child is a merge candidate even with a detached sibling alive"
    );
    let results = fixture.store.task_results(turn).expect("results");
    let plain_result = results
        .iter()
        .find(|row| row.task_id == plain.task_id)
        .expect("the plain child's result");
    assert!(
        plain_result.consumed_at.is_some(),
        "the plain child's result was consumed by the merge: {plain_result:?}"
    );
    let terminal_before = turn_terminal_event(&fixture.store, turn);

    let finish = fixture.service.finish_after_terminal(turn).await;
    assert_eq!(
        finish.continued,
        vec![detached.task_id.clone()],
        "{finish:?}"
    );
    let end = fixture.service.end_turn(turn);
    assert!(end.kept, "{end:?}");

    fixture.gate.release("后台写一胎").await;
    wait_row_state(&fixture.store, turn, &detached.task_id, "settled").await;
    assert_eq!(
        std::fs::read_to_string(fixture.workspace.join("result.txt")).expect("still merged"),
        "written by 普通写一胎\n",
        "the late detached result does not overwrite the merged plain result"
    );
    assert_eq!(
        turn_terminal_event(&fixture.store, turn),
        terminal_before,
        "the late detached result leaves the delivered terminal alone"
    );

    let next_provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("the next turn reads the detached receipt"),
    ])));
    run_parent_turn(
        &fixture,
        Arc::clone(&next_provider),
        "session:parent",
        "branch:main",
        "turn:delivery-mixed-next",
        "submission:delivery-mixed-next",
        "what finished?",
    )
    .await;
    let sent = joined_requests(&next_provider);
    assert!(sent.contains(&detached.task_id), "{sent}");
    assert!(
        sent.contains("child finished after it was released"),
        "{sent}"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_user_stop_still_cancels_a_held_detached_child_after_parent_delivery() {
    use pet_kernel::event::TerminalState;
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};

    let fixture = delivery_fixture("delivery-stop", None);
    let turn = "turn:delivery-stop";
    fixture
        .service
        .begin_turn(turn, fixture.workspace.clone(), Some(32))
        .expect("the parent ledger");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![parent_spawn_tool_call("后台待停", "read_only", true)]),
        ScriptedTurn::text("the parent delivered before the user pressed Stop"),
    ])));
    let report = run_parent_turn(
        &fixture,
        Arc::clone(&provider),
        "session:parent",
        "branch:main",
        turn,
        "submission:delivery-stop",
        "spawn a detached child and deliver",
    )
    .await;
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    let child = fixture
        .store
        .task_children(turn)
        .expect("children")
        .remove(0);
    assert!(child.detached && child.state == "running", "{child:?}");

    let finish = fixture.service.finish_after_terminal(turn).await;
    assert_eq!(finish.continued, vec![child.task_id.clone()], "{finish:?}");

    let stop = fixture.service.cancel_parent(turn).await;
    assert!(
        stop.settled >= 1,
        "a user Stop still settles the detached child: {stop:?}"
    );
    let stopped = fixture.service.child(&child.task_id).expect("child");
    assert!(stopped.phase.is_terminal(), "{stopped:?}");
    assert_eq!(
        stopped.result.expect("result").kind,
        ResultKind::Cancelled,
        "a user Stop is a cancellation"
    );
    wait_row_state(&fixture.store, turn, &child.task_id, "settled").await;
    assert!(
        fixture.gate.released().is_empty(),
        "the stop ends the held child instead of letting it run to completion"
    );
    let end = fixture.service.end_turn(turn);
    assert!(!end.kept, "nothing is left live after the stop: {end:?}");
}

#[tokio::test(flavor = "current_thread", start_paused = true)]
async fn an_unsettled_plain_write_child_still_blocks_prepare_merge() {
    let root = temp_root("merge-plain-blocked");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, gate) = service_with(&root, &store, 2, 32);
    let turn = "turn:plain-blocked";
    let parent = ParentScope::turn(turn, "session:parent", root.join("workspace"), 32);
    let receipt = service
        .spawn(&parent, request("普通写一胎", false, Some("executor")))
        .await
        .expect("spawn");
    wait_phase(&service, &receipt.task_id, ChildPhase::Running).await;
    let identity = pet_kernel::Identity::new(
        "profile:f3b",
        "instance:f3b",
        1,
        "backend:local-harness",
        "session:parent",
        "branch:main",
    )
    .with_turn(turn);
    // The clock is paused; a delivery-time wait would auto-advance it. The read must not.
    let before = tokio::time::Instant::now();
    let error = service
        .prepare_merge(&identity)
        .await
        .expect_err("an unsettled plain write child is still a delivery dependency");
    let waited = tokio::time::Instant::now() - before;
    assert_eq!(
        waited,
        Duration::ZERO,
        "prepare_merge reports Pending without opening a second close window"
    );
    assert!(
        error.contains("child tasks have not settled"),
        "the existing contract is kept for a plain child: {error}"
    );
    assert!(
        matches!(
            service.merge_readiness(&identity),
            Ok(pet_harness::tasks::service::MergeReadiness::Pending { .. })
        ),
        "the three-way answer names the same unsettled dependency"
    );
    assert!(
        gate.released().is_empty(),
        "prepare_merge never releases or settles the plain child"
    );
    gate.release("普通写一胎").await;
    wait_row_state(&store, turn, &receipt.task_id, "settled").await;
}

// ---------------------------------------------------------------------------
// ⑩ P1-5：最后一个 detached child 的冻结结算在存储恢复后自动重放
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_last_detached_child_refused_settlement_retries_when_the_store_recovers() {
    use pet_harness::async_inputs::AsyncInputs;
    use pet_kernel::ports::{AsyncInputSource, AsyncWaitReadiness, AsyncWaitSelector};
    use pet_kernel::Identity;
    use pet_tools::background::BackgroundProcesses;

    let root = temp_root("retry-single-detached");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true));
    let (service, gate) = service_with(&root, &store, 2, 32);
    let turn = "turn:retry-single-detached";
    let identity = Identity::new(
        "profile:f3b",
        "instance:f3b",
        1,
        "backend:local-harness",
        "session:parent",
        "branch:main",
    )
    .with_turn(turn);
    store
        .record_turn_start(&identity, turn, None)
        .expect("turn row recorded");
    let parent = ParentScope::turn(turn, "session:parent", root.join("workspace"), 32);
    let child = service
        .spawn(&parent, request("最后一胎", true, Some("executor")))
        .await
        .expect("the last detached child spawns");
    wait_phase(&service, &child.task_id, ChildPhase::Running).await;
    wait_started(&gate, 1).await;
    assert!(
        service.end_turn(turn).kept,
        "the running detached child keeps the turn's pool"
    );
    let finish = service.finish_after_terminal(turn).await;
    assert_eq!(finish.continued, vec![child.task_id.clone()], "{finish:?}");
    assert_eq!(
        service
            .ledger(turn)
            .expect("ledger")
            .child_reserved(&child.task_id),
        2,
        "the spawn's reservation is held until the settlement is written"
    );

    let inputs = Arc::new(AsyncInputs::new(
        store.clone(),
        Arc::clone(&service),
        Arc::new(BackgroundProcesses::new()),
    ));
    let waiting = {
        let source: Arc<dyn AsyncInputSource> = inputs.async_inputs();
        let identity = identity.clone();
        let task_id = child.task_id.clone();
        tokio::spawn(async move {
            source
                .wait(
                    &identity,
                    AsyncWaitSelector::Id(task_id),
                    Duration::from_secs(5),
                    CancelToken::new(),
                )
                .await
        })
    };
    tokio::time::sleep(Duration::from_millis(20)).await;
    assert!(
        !waiting.is_finished(),
        "wait is blocked while the detached child is still running"
    );

    let raw = refuse_settle_writes(&root);
    gate.release("最后一胎").await;
    wait_settle_attempt(&service, &child.task_id).await;

    let failure = service.settlement_failure(&child.task_id);
    assert!(
        failure
            .as_deref()
            .unwrap_or_default()
            .contains("settle refused for this test"),
        "the store's refusal is the pending settlement's reason: {failure:?}"
    );
    assert_eq!(durable_row(&store, turn, &child.task_id).state, "running");
    assert!(
        store.task_live_ids().iter().any(|id| id == &child.task_id),
        "the liveness claim stays held while the row is not written"
    );
    assert_eq!(
        service
            .ledger(turn)
            .expect("ledger")
            .child_reserved(&child.task_id),
        2,
        "the reservation stays held while the row is not written"
    );
    assert!(store.task_results(turn).expect("results").is_empty());
    assert!(
        !waiting.is_finished(),
        "a refused settlement must not wake wait as if it had finished"
    );

    raw.execute_batch("DROP TRIGGER refuse_task_settle")
        .expect("the fault is removed");
    drop(raw);
    // No manual `retry_pending_settlements` call: the runner's own Weak/backoff task must
    // replay the frozen settlement once the store accepts writes again.

    let readiness = tokio::time::timeout(Duration::from_secs(10), waiting)
        .await
        .expect("wait wakes after the automatic retry")
        .expect("the wait task joins");
    match readiness {
        AsyncWaitReadiness::Item(item) => {
            assert_eq!(item.task_id, child.task_id);
            assert_eq!(item.status, "committed", "{item:?}");
            assert_eq!(item.receipt, Some(format!("{}@1", child.task_id)));
            assert!(
                item.summary
                    .contains("child finished after it was released"),
                "{item:?}"
            );
        }
        other => panic!("wait did not receive the settled result: {other:?}"),
    }

    wait_row_state(&store, turn, &child.task_id, "settled").await;
    assert!(
        service.settlement_failure(&child.task_id).is_none(),
        "the retried record is no longer pending"
    );
    let results = store.task_results(turn).expect("results");
    assert_eq!(
        results.len(),
        1,
        "the automatic retry publishes exactly one result: {results:?}"
    );
    assert_eq!(results[0].kind, "committed");
    assert_eq!(results[0].result_revision, 1);
    assert!(
        !store.task_live_ids().iter().any(|id| id == &child.task_id),
        "the live claim is released with the published record: {:?}",
        store.task_live_ids()
    );
    assert!(
        service.held_turns().is_empty(),
        "the finished parent state is reclaimed: {:?}",
        service.held_turns()
    );
    let budget = store
        .task_budget_audit(turn)
        .expect("budget audit readable")
        .expect("the reclaimed turn's budget row");
    assert_eq!(
        budget["available"],
        json!(32),
        "the reservation came back to the pool with the settlement: {budget}"
    );
}
