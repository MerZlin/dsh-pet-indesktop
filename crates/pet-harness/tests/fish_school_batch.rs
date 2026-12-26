//! F3 Task 1: the **batch** shape of `task.spawn` and the shared brief.
//!
//! Design: `docs/design/FISH-SCHOOL-MULTI-MODEL-DESIGN-2026-11-22.md` §7/§10;
//! plan: `docs/plans/FISH-SCHOOL-F3-BATCH-AND-UI-2026-11-22.md` Task 1.
//!
//! What this file pins, and nothing else (the queue, resume and the UI are Tasks 2/3):
//!
//! 1. `task.spawn{shared, tasks:[…]}` carries 2–4 role jobs; the shared goal/constraints/
//!    acceptance are written **once** and each item narrows them;
//! 2. every preflight refusal happens **before any side effect**: duplicate role+job, empty
//!    brief, an item naming a model, more than four items, two isolated-write items claiming
//!    the same files — no task id, no row, no reservation, no child;
//! 3. after preflight, a partly-failing batch is allowed: each item is recorded in **input
//!    order** as started (with its task id) or not started (with the reason), never silently;
//! 4. the durable row carries the brief, so a restart still reads what the child was told;
//! 5. `child_system_section` states goal/duty/boundary/acceptance/constraints and tells the
//!    child to hand gaps back to the parent instead of asking the end user;
//! 6. the single-job shape is unchanged (no brief, same receipt).

use std::collections::BTreeSet;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};

use pet_harness::config_service::EXECUTION_NAMESPACE;
use pet_harness::config_service::{ConfigService, LiveState, PatchReply, PatchRequest};
use pet_harness::tasks::{
    child_system_section, BatchItemOutcome, BatchItemRequest, BatchRequest, ChildBrief,
    ChildIdentity, ChildPhase, ChildPlan, ChildRunContext, ChildRunOutcome, ChildRunner,
    ChildSpawnFacts, ParentFinish, ParentScope, ResultKind, SpawnRequest, TaskBudget, TaskConfig,
    TaskControlBridge, TaskError, TaskService, TaskWiring, VerificationState, WorkspaceMode,
};
use pet_kernel::event::Outcome;
use pet_kernel::ports::{BoxFut, Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};
use pet_store::{Store, StoreOptions};
use pet_tools::tasks::{spawn_shape, SpawnShape, TaskControl, TaskSpawn};

// ---------------------------------------------------------------------------
// fixture: a store, a service, a runner that only settles
// ---------------------------------------------------------------------------

fn temp_root(label: &str) -> PathBuf {
    let unique = format!(
        "fish-batch-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    );
    let root = std::env::temp_dir().join(unique);
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("temp root");
    root
}

fn open_store(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root.join("store"),
        "profile:batch",
        "instance:batch",
        1,
    ))
    .expect("store opens")
}

fn connections_document(_roles: Value) -> Value {
    json!({
        "connections": [
            {
                "connectionId": "conn:main",
                "label": "主连接",
                "protocol": "openai_chat",
                "baseUrl": "https://main.example.invalid/v1",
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
                "protocol": "anthropic_messages",
                "baseUrl": "http://127.0.0.1:9/v1",
                "credentialRef": "provider/work",
                "models": [
                    {"id": "work-model", "facts": {
                        "contextWindow": {"value": 32768, "source": "user"},
                        "maxOutputTokens": {"value": 4096, "source": "user"},
                        "toolCalling": {"state": "supported", "source": "user"}
                    }},
                    {"id": "review-model", "facts": {
                        "contextWindow": {"value": 16384, "source": "user"},
                        "maxOutputTokens": {"value": 2048, "source": "user"},
                        "toolCalling": {"state": "supported", "source": "user"}
                    }}
                ],
            },
        ],
        "assistantModelRef": {"connectionId": "conn:main", "modelId": "main-model"},
        "sessionModelRefs": {},
        "fishSchool": {"enabled": true},
    })
}

fn role(role_id: &str, kind: &str, model: (&str, &str)) -> Value {
    json!({
        "roleId": role_id,
        "name": role_id,
        "kind": kind,
        "modelRef": {"connectionId": model.0, "modelId": model.1},
        "enabled": true,
        "instructions": "",
    })
}

fn three_roles() -> Value {
    json!([
        role("coordinator", "coordinator", ("conn:main", "main-model")),
        role("executor", "executor", ("conn:work", "work-model")),
        role("reviewer", "reviewer", ("conn:work", "review-model")),
    ])
}

fn seed_connections(store: &Store, document: Value) {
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
                mutation_id: format!("mutation:batch-{}", pet_kernel::time::now_epoch_millis()),
            },
            &LiveState::idle(),
        )
        .expect("patch runs")
    {
        PatchReply::Committed(_) => {}
        PatchReply::Conflict(_) => panic!("the seed patch conflicted"),
    }
}

/// The child context of the last child that ran, so `child_system_section` can be read for what
/// the child was **really** given (not for what the test hoped it was given).
type Seen = Arc<Mutex<Vec<ChildRunContext>>>;

struct Settle {
    runs: Arc<AtomicUsize>,
    seen: Seen,
    /// `true` = the child stays running until the test's runtime is dropped. That is how the
    /// cap is observed honestly: the limit counts **running** children, and an instantly
    /// settling child is not one.
    hold: bool,
}

impl ChildRunner for Settle {
    fn run(&self, ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        self.runs.fetch_add(1, Ordering::SeqCst);
        self.seen.lock().expect("seen").push(ctx);
        let hold = self.hold;
        Box::pin(async move { finish(hold).await })
    }

    fn pin(&self, _facts: &ChildSpawnFacts) -> Result<Option<Box<dyn ChildPlan>>, TaskError> {
        Ok(Some(Box::new(SettlePlan {
            runs: Arc::clone(&self.runs),
            seen: Arc::clone(&self.seen),
            hold: self.hold,
        })))
    }
}

struct SettlePlan {
    runs: Arc<AtomicUsize>,
    seen: Seen,
    hold: bool,
}

impl ChildPlan for SettlePlan {
    fn identity(&self) -> Option<ChildIdentity> {
        // A plan that can say what it runs as: a resume freezes this into the row and rebuilds
        // from it. / are the fixture's real entries, so the snapshot the
        // service takes is executable (protocol, endpoint, both limits, facts).
        Some(ChildIdentity {
            provider: "test-provider".to_string(),
            model_id: "work-model".to_string(),
            connection_id: Some("conn:work".to_string()),
            protocol: Some("anthropic_messages".to_string()),
        })
    }

    fn into_run(
        self: Box<Self>,
        ctx: ChildRunContext,
        _cancel: CancelToken,
    ) -> BoxFut<'static, ChildRunOutcome> {
        self.runs.fetch_add(1, Ordering::SeqCst);
        self.seen.lock().expect("seen").push(ctx);
        let hold = self.hold;
        Box::pin(async move { finish(hold).await })
    }
}

/// The child's own turn: either it settles at once, or it stays running (see `Settle::hold`).
async fn finish(hold: bool) -> ChildRunOutcome {
    if hold {
        tokio::time::sleep(std::time::Duration::from_secs(30)).await;
    }
    settled()
}

fn settled() -> ChildRunOutcome {
    ChildRunOutcome {
        kind: ResultKind::Committed,
        summary: "done".to_string(),
        changed_paths: Vec::new(),
        artifact_refs: Vec::new(),
        verification_state: VerificationState::Unverified,
    }
}

fn service(root: &Path, store: &Store, cap: usize) -> (Arc<TaskService>, Seen, Arc<AtomicUsize>) {
    service_with(root, store, cap, true)
}

/// `hold = false` settles each child at once, which is what a "did the row land, then restart"
/// test needs: no child is left running, so the service can be dropped and the store reopened.
fn service_with(
    root: &Path,
    store: &Store,
    cap: usize,
    hold: bool,
) -> (Arc<TaskService>, Seen, Arc<AtomicUsize>) {
    let runs = Arc::new(AtomicUsize::new(0));
    let seen: Seen = Arc::new(Mutex::new(Vec::new()));
    let runner: Arc<dyn ChildRunner> = Arc::new(Settle {
        runs: Arc::clone(&runs),
        seen: Arc::clone(&seen),
        hold,
    });
    // The gated fixture ignores its cancel token until the test releases it, so a short idle
    // drain keeps the stop-path tests fast; production defaults to 20 s.
    let service = TaskService::new(
        TaskConfig::new(cap).with_cancel_drain_idle_ms(80),
        runner,
        root.join("tasks"),
    )
    .with_store(store.clone());
    (service, seen, runs)
}

fn scope(turn: &str, workspace: &Path) -> ParentScope {
    ParentScope::turn(turn, "session:parent", workspace, 32)
}

fn item(role_id: &str, task: &str) -> BatchItemRequest {
    BatchItemRequest {
        request: SpawnRequest {
            task: task.to_string(),
            workspace_mode: if role_id == "executor" {
                WorkspaceMode::IsolatedWrite
            } else {
                WorkspaceMode::ReadOnly
            },
            allowed_paths: Vec::new(),
            budget: TaskBudget::requests(1),
            deadline_ms: None,
            role_id: Some(role_id.to_string()),
            detach: false,
            origin: Default::default(),
        },
        brief: ChildBrief::default(),
    }
}

fn shared() -> ChildBrief {
    ChildBrief {
        goal: "把这次评审的结论整理成两份材料".to_string(),
        constraints: vec!["不要改 public API".to_string()],
        acceptance: vec!["两份材料都能被独立复现".to_string()],
    }
}

fn workspace(root: &Path) -> PathBuf {
    let dir = root.join("workspace");
    std::fs::create_dir_all(&dir).expect("workspace");
    dir
}

fn tool_context(root: &Path) -> ToolContext {
    ToolContext {
        identity: Identity::new(
            "profile:batch",
            "instance:batch",
            1,
            "backend:x",
            "session:batch",
            "branch:batch",
        ),
        workspace_root: root.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

fn batch_arguments() -> Value {
    json!({
        "shared": {
            "goal": "把这次评审的结论整理成两份材料",
            "constraints": ["不要改 public API"],
            "acceptance": ["两份材料都能被独立复现"],
        },
        "tasks": [
            {"roleId": "executor", "task": "写材料 A", "acceptance": ["A 里有结论"]},
            {"roleId": "reviewer", "task": "写材料 B"},
        ],
    })
}

// ---------------------------------------------------------------------------
// ① the tool parses the batch shape (and refuses before anything runs)
// ---------------------------------------------------------------------------

#[test]
fn the_batch_shape_parses_into_two_items_and_one_shared_brief() {
    let root = temp_root("parse");
    let ctx = tool_context(&root);
    let shape = spawn_shape(&batch_arguments(), &ctx).expect("the batch parses");
    let SpawnShape::Batch(batch) = shape else {
        panic!("a call with `tasks` is a batch, not a single spawn");
    };
    assert_eq!(batch.items.len(), 2);
    assert_eq!(batch.items[0].call.role_id.as_deref(), Some("executor"));
    assert_eq!(batch.items[1].call.role_id.as_deref(), Some("reviewer"));
    assert_eq!(batch.shared.goal, "把这次评审的结论整理成两份材料");
    // 每项收窄：第一项自己多一条验收，第二项没有
    assert_eq!(batch.items[0].acceptance, vec!["A 里有结论".to_string()]);
    assert!(batch.items[1].acceptance.is_empty());
}

#[test]
fn a_batch_of_one_or_five_items_is_refused() {
    let root = temp_root("count");
    let ctx = tool_context(&root);

    let mut one = batch_arguments();
    one["tasks"] = json!([{"roleId": "executor", "task": "只有一项"}]);
    let error = spawn_shape(&one, &ctx).expect_err("一件不算批量");
    assert!(error.message.contains('2'), "{}", error.message);

    let mut five = batch_arguments();
    five["tasks"] = json!([
        {"roleId": "executor", "task": "一"},
        {"roleId": "reviewer", "task": "二"},
        {"roleId": "coordinator", "task": "三"},
        {"roleId": "executor", "task": "四"},
        {"roleId": "reviewer", "task": "五"},
    ]);
    let error = spawn_shape(&five, &ctx).expect_err("超过四件要拒");
    assert!(error.message.contains('4'), "{}", error.message);
}

#[test]
fn a_duplicate_role_and_task_pair_is_refused() {
    let root = temp_root("dupe");
    let ctx = tool_context(&root);
    let mut arguments = batch_arguments();
    arguments["tasks"] = json!([
        {"roleId": "executor", "task": "写材料 A"},
        {"roleId": "executor", "task": "写材料 A"},
    ]);
    let error = spawn_shape(&arguments, &ctx).expect_err("两次一样的分工没有意义");
    assert!(error.message.contains("executor"), "{}", error.message);
}

#[test]
fn an_empty_shared_brief_is_refused_but_a_narrow_one_is_not() {
    let root = temp_root("brief-shape");
    let ctx = tool_context(&root);

    let mut empty = batch_arguments();
    empty["shared"] = json!({"goal": "  ", "constraints": [], "acceptance": []});
    let error = spawn_shape(&empty, &ctx).expect_err("没有共同目标就不是一次分工");
    assert!(error.message.contains("goal"), "{}", error.message);

    let mut narrow = batch_arguments();
    narrow["shared"] = json!({"goal": "整理评审结论"});
    assert!(
        spawn_shape(&narrow, &ctx).is_ok(),
        "只写目标也是合法的共同 brief"
    );
}

#[test]
fn an_item_cannot_name_a_model() {
    let root = temp_root("model");
    let ctx = tool_context(&root);
    let mut arguments = batch_arguments();
    arguments["tasks"][1]["model"] = json!("gpt-x");
    let error = spawn_shape(&arguments, &ctx).expect_err("模型只能来自角色");
    assert!(error.message.contains("roleId"), "{}", error.message);
}

#[test]
fn two_isolated_write_items_cannot_claim_the_same_files() {
    let root = temp_root("conflict");
    let ctx = tool_context(&root);
    let mut overlapping = batch_arguments();
    overlapping["tasks"] = json!([
        {"roleId": "executor", "task": "改 A", "workspaceMode": "isolated_write",
         "allowedPaths": ["src/a.rs"]},
        {"roleId": "reviewer", "task": "也改 A", "workspaceMode": "isolated_write",
         "allowedPaths": ["src"]},
    ]);
    let error = spawn_shape(&overlapping, &ctx).expect_err("同一批两块写会互相冲突");
    assert!(error.message.contains("src"), "{}", error.message);

    // 不重叠就不拦
    let mut disjoint = batch_arguments();
    disjoint["tasks"] = json!([
        {"roleId": "executor", "task": "改 A", "workspaceMode": "isolated_write",
         "allowedPaths": ["src/a.rs"]},
        {"roleId": "reviewer", "task": "改 B", "workspaceMode": "isolated_write",
         "allowedPaths": ["docs/b.md"]},
    ]);
    assert!(spawn_shape(&disjoint, &ctx).is_ok());
}

#[test]
fn the_single_shape_is_unchanged() {
    let root = temp_root("single-shape");
    let ctx = tool_context(&root);
    let arguments = json!({"task": "读一下这个文件", "roleId": "executor"});
    let shape = spawn_shape(&arguments, &ctx).expect("单任务还是老样子");
    let SpawnShape::Single(call) = shape else {
        panic!("no `tasks` means a single spawn");
    };
    assert_eq!(call.role_id.as_deref(), Some("executor"));
    assert_eq!(call.task, "读一下这个文件");
}

// ---------------------------------------------------------------------------
// ①b one template ×N: `shards`
// ---------------------------------------------------------------------------
//
// A shard is the **tool's** expansion, not the service's: `batch_call` turns one item into k
// items before the duplicate pre-check and before `spawn_batch`. That is deliberate — the queue,
// the budget, the events, cancel and resume then keep working on ordinary children, and the
// service did not have to learn a second shape. These tests drive the seam the product
// registers (`spawn_shape` → `TaskControlBridge::spawn_batch`), so "expanded" is measured on
// what the service actually received, not on a struct the tool built for itself.

/// The tool context of a parent **turn** that owns a ledger, so the bridge can find its pool.
fn shard_context(root: &Path, turn: &str) -> ToolContext {
    ToolContext {
        identity: Identity::new(
            "profile:batch",
            "instance:batch",
            1,
            "backend:x",
            "session:batch",
            "branch:batch",
        )
        .with_turn(turn),
        workspace_root: root.to_path_buf(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

/// The instructions the runner was actually handed, once `want` distinct ones have run.
///
/// The runner records as each child starts, so this is the evidence that the k shards did not
/// collapse into one child with one text.
async fn wait_instructions(seen: &Seen, want: usize) -> Vec<String> {
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
    loop {
        let mut unique: Vec<String> = seen
            .lock()
            .expect("seen")
            .iter()
            .map(|ctx| ctx.instruction.clone())
            .collect();
        unique.sort();
        unique.dedup();
        if unique.len() >= want {
            return unique;
        }
        assert!(
            std::time::Instant::now() < deadline,
            "只有 {} 个 child 跑起来：{unique:?}",
            unique.len()
        );
        tokio::task::yield_now().await;
        tokio::time::sleep(std::time::Duration::from_millis(2)).await;
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn shards_expand_one_template_into_three_children_with_their_own_share_text() {
    let root = temp_root("shards-expand");
    let ws = workspace(&root);
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, seen, _runs) = service(&root, &store, 4);
    let turn = "turn:shards";
    tasks.begin_turn(turn, &ws, Some(32)).expect("the ledger");
    let ctx = shard_context(&root, turn);

    // **One** item, three copies: the headline case ("同一个模板派 3 份"). A single item is a
    // batch here because the batch is measured after expansion.
    let mut arguments = batch_arguments();
    arguments["tasks"] = json!([
        {"roleId": "executor", "task": "筛第 k 份用例", "shards": 3},
    ]);
    let SpawnShape::Batch(batch) =
        spawn_shape(&arguments, &ctx).expect("`shards` 是批量项自己的字段")
    else {
        panic!("`tasks` is a batch")
    };
    assert_eq!(batch.items.len(), 3, "一份 3 片展开成 3 个 child");
    let texts: Vec<&str> = batch
        .items
        .iter()
        .map(|item| item.call.task.as_str())
        .collect();
    assert_eq!(
        texts,
        vec![
            "筛第 k 份用例（1/3）",
            "筛第 k 份用例（2/3）",
            "筛第 k 份用例（3/3）"
        ],
        "每片带 k/N，模型和孩子都能对上号"
    );
    for item in &batch.items {
        assert_eq!(
            item.call.role_id.as_deref(),
            Some("executor"),
            "片子不换角色"
        );
    }

    let bridge = TaskControlBridge::new(Arc::clone(&tasks), TaskWiring::default());
    let reply = bridge.spawn_batch(batch).await.expect("批量到达服务");
    assert!(reply.refusal.is_none(), "{reply:?}");
    assert_eq!(reply.items.len(), 3, "每条展开项一条结果");
    let ids: BTreeSet<String> = reply
        .items
        .iter()
        .filter_map(|item| item.task_id.clone())
        .collect();
    assert_eq!(ids.len(), 3, "三个独立的 child，id 各不相同：{ids:?}");
    for entry in &reply.items {
        assert!(entry.started && !entry.queued, "{entry:?}");
        assert!(entry.error.is_none(), "{entry:?}");
    }
    // 每片按**自己的**文本跑：展开不是把同一句话发三遍
    let instructions = wait_instructions(&seen, 3).await;
    for k in 1..=3 {
        let want = format!("筛第 k 份用例（{k}/3）");
        assert!(
            instructions.iter().any(|text| text == &want),
            "缺少 `{want}`：{instructions:?}"
        );
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn shards_that_would_exceed_four_children_are_refused_before_anything_is_created() {
    let root = temp_root("shards-cap");
    let ws = workspace(&root);
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, seen, runs) = service(&root, &store, 4);
    let turn = "turn:shards-over";
    tasks.begin_turn(turn, &ws, Some(32)).expect("the ledger");
    let ctx = shard_context(&root, turn);

    // 3 + 2 = 5: the cap is on the **expanded** count, not on the number of items written.
    let mut arguments = batch_arguments();
    arguments["tasks"] = json!([
        {"roleId": "executor", "task": "筛第 k 份用例", "shards": 3},
        {"roleId": "reviewer", "task": "写材料 B", "shards": 2},
    ]);
    let error = spawn_shape(&arguments, &ctx).expect_err("展平后超过四件要拒");
    assert!(error.message.contains('4'), "{}", error.message);
    assert!(
        error.message.contains('5'),
        "它要说清展平后是几件：{}",
        error.message
    );
    // 拒绝发生在任何副作用之前：没有行、没有队列、runner 一次都没被叫过
    assert!(tasks.list(turn).is_empty(), "被拒的批次不许留下 child");
    assert!(store.task_children(turn).expect("read").is_empty());
    assert_eq!(runs.load(Ordering::SeqCst), 0, "被拒的批次不许起 child");
    assert!(seen.lock().expect("seen").is_empty());

    // 片子数量本身也有界：1 片就是这一项，5 片不是一次分工
    let mut one = batch_arguments();
    one["tasks"] = json!([
        {"roleId": "executor", "task": "写材料 A", "shards": 1},
        {"roleId": "reviewer", "task": "写材料 B"},
    ]);
    let error = spawn_shape(&one, &ctx).expect_err("1 片不该写成 shards");
    assert!(error.message.contains("shards"), "{}", error.message);
    let mut many = batch_arguments();
    many["tasks"] = json!([
        {"roleId": "executor", "task": "写材料 A", "shards": 9},
        {"roleId": "reviewer", "task": "写材料 B"},
    ]);
    let error = spawn_shape(&many, &ctx).expect_err("9 片超出一项的上限");
    assert!(error.message.contains('4'), "{}", error.message);
    assert!(store.task_children(turn).expect("read").is_empty());
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn shards_of_one_template_queue_like_any_other_child_when_the_cap_is_full() {
    let root = temp_root("shards-queue");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, gate) = gated_service(&root, &store, 2);
    let ws = workspace(&root);
    let turn = "turn:shards-queue";
    tasks.begin_turn(turn, &ws, Some(32)).expect("the ledger");
    let ctx = shard_context(&root, turn);

    let mut arguments = batch_arguments();
    arguments["tasks"] = json!([
        {"roleId": "executor", "task": "筛第 k 份用例", "shards": 4},
    ]);
    let SpawnShape::Batch(batch) = spawn_shape(&arguments, &ctx).expect("4 片是合法的上限")
    else {
        panic!("`tasks` is a batch")
    };
    let bridge = TaskControlBridge::new(Arc::clone(&tasks), TaskWiring::default());
    let reply = bridge.spawn_batch(batch).await.expect("批量到达服务");
    assert!(reply.refusal.is_none(), "{reply:?}");
    assert_eq!(reply.items.len(), 4);

    // cap 2：前两片开跑，后两片排队 —— 与普通批量同一套队列
    for entry in &reply.items[..2] {
        assert!(entry.started && !entry.queued, "{entry:?}");
        assert!(entry.error.is_none(), "{entry:?}");
    }
    for entry in &reply.items[2..] {
        assert!(!entry.started, "cap 已满：不许直接开跑：{entry:?}");
        assert!(entry.queued, "cap 已满：应当是 queued：{entry:?}");
        assert!(entry.error.is_none(), "排队不是失败：{entry:?}");
        assert!(entry.task_id.is_some(), "排队的孩子也有真实 id：{entry:?}");
    }
    assert_eq!(
        gate.started(),
        vec!["筛第 k 份用例（1/4）", "筛第 k 份用例（2/4）"],
        "只有两片真的跑了"
    );
    for entry in &reply.items[2..] {
        let child = tasks
            .child(entry.task_id.as_deref().unwrap())
            .expect("child");
        assert_eq!(child.phase, ChildPhase::Queued, "{child:?}");
        assert_eq!(
            child.reserved_requests, 0,
            "排队的孩子不该预占预算：{child:?}"
        );
    }
}

// ---------------------------------------------------------------------------
// ①c the real entry point: `prepare` reads **both** shapes
// ---------------------------------------------------------------------------
//
// The loop rejects a call in `Tool::prepare`, before `execute` runs
// (`pet-loop/src/runner/tool_call.rs`). Everything above drives `spawn_shape` and
// `bridge.spawn_batch` directly, so a `prepare` that only knew the single shape stayed green
// while every real batch was turned away with "`task` … cannot be empty". These tests go
// through the tool itself — the seam the product actually calls — and each of them fails if
// `prepare` is put back to reading every call as a single spawn.

fn spawn_tool(tasks: &Arc<TaskService>) -> TaskSpawn {
    TaskSpawn::new(Arc::new(TaskControlBridge::new(
        Arc::clone(tasks),
        TaskWiring::default(),
    )))
}

/// The parent-turn context with the operation id bound, which `prepare` requires: production
/// binds it per call (`tool_context(&operation_id, …)` → `Identity::with_operation`) before
/// asking the tool to parse the arguments.
fn prepare_context(root: &Path, turn: &str) -> ToolContext {
    let mut ctx = shard_context(root, turn);
    ctx.identity = ctx.identity.with_operation(&format!("op:{turn}"));
    ctx
}

fn tool_answer(execution: &pet_kernel::ports::ToolExecution) -> Value {
    serde_json::from_slice(execution.output.as_deref().expect("an answer"))
        .expect("the tool's answer is JSON")
}

/// The durable rows of `turn`, once `want` of them exist: a row is written at spawn, but the
/// service may finish the transaction just after the call returns.
async fn wait_rows(store: &Store, turn: &str, want: usize) -> Vec<pet_store::TaskChildRow> {
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
    loop {
        let rows = store.task_children(turn).expect("read task_children");
        if rows.len() >= want {
            return rows;
        }
        assert!(
            std::time::Instant::now() < deadline,
            "只有 {} 行 child，等不到 {want}",
            rows.len()
        );
        tokio::time::sleep(std::time::Duration::from_millis(5)).await;
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_two_item_batch_passes_prepare_and_starts_two_children() {
    let root = temp_root("prepare-batch");
    let ws = workspace(&root);
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, seen, _runs) = service(&root, &store, 4);
    let turn = "turn:prepare-batch";
    tasks.begin_turn(turn, &ws, Some(32)).expect("the ledger");
    let ctx = prepare_context(&root, turn);
    let tool = spawn_tool(&tasks);

    // Two jobs and **no** top-level `task`: the shape the descriptor advertises, and the one
    // the loop refused because `prepare` read it as a single spawn with an empty instruction.
    let prepared = tool
        .prepare(&batch_arguments(), &ctx)
        .expect("a batch is a valid call, not a single spawn with an empty `task`");
    assert_eq!(
        prepared.arguments["tasks"].as_array().map(Vec::len),
        Some(2),
        "prepare hands `execute` the batch it was given"
    );

    let execution = tool
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await;
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let body = tool_answer(&execution);
    assert_eq!(body["kind"], json!("batch"), "{body}");
    assert_eq!(body["started"], json!(2), "{body}");
    assert_eq!(body["total"], json!(2), "{body}");
    assert_eq!(body["items"][0]["roleId"], json!("planner"), "{body}");
    assert_eq!(body["items"][1]["roleId"], json!("reviewer"), "{body}");
    let ids: BTreeSet<String> = body["items"]
        .as_array()
        .expect("items")
        .iter()
        .filter_map(|entry| entry["taskId"].as_str().map(str::to_string))
        .collect();
    assert_eq!(ids.len(), 2, "两个 child 各有自己的 id：{body}");

    // The durable side of the same fact: two rows, each naming the role the parent asked for
    // (an empty role is the symptom the real machine showed for the refused single child).
    let rows = wait_rows(&store, turn, 2).await;
    assert_eq!(rows.len(), 2, "两个 child 各一行：{rows:?}");
    let roles: BTreeSet<String> = rows.iter().filter_map(|row| row.role_id.clone()).collect();
    assert_eq!(
        roles,
        BTreeSet::from(["planner".to_string(), "reviewer".to_string()]),
        "role 不能是空：{rows:?}"
    );

    // 每项按自己的话跑，不是把同一句话发给两个 child
    let instructions = wait_instructions(&seen, 2).await;
    assert!(
        instructions.contains(&"写材料 A".to_string()),
        "{instructions:?}"
    );
    assert!(
        instructions.contains(&"写材料 B".to_string()),
        "{instructions:?}"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn shards_pass_prepare_and_expand_to_three_children_with_their_share_text() {
    let root = temp_root("prepare-shards");
    let ws = workspace(&root);
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, seen, _runs) = service(&root, &store, 4);
    let turn = "turn:prepare-shards";
    tasks.begin_turn(turn, &ws, Some(32)).expect("the ledger");
    let ctx = prepare_context(&root, turn);
    let tool = spawn_tool(&tasks);

    let mut arguments = batch_arguments();
    arguments["tasks"] = json!([
        {"roleId": "executor", "task": "筛第 k 份用例", "shards": 3},
    ]);
    let prepared = tool
        .prepare(&arguments, &ctx)
        .expect("one item with `shards` is a batch and passes prepare");
    let execution = tool
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await;
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let body = tool_answer(&execution);
    assert_eq!(
        body["total"],
        json!(3),
        "一份 3 片展开成 3 个 child：{body}"
    );
    assert_eq!(body["started"], json!(3), "{body}");
    let ids: BTreeSet<String> = body["items"]
        .as_array()
        .expect("items")
        .iter()
        .filter_map(|entry| entry["taskId"].as_str().map(str::to_string))
        .collect();
    assert_eq!(ids.len(), 3, "三个独立的 child：{body}");
    for entry in body["items"].as_array().expect("items") {
        assert_eq!(entry["roleId"], json!("planner"), "片子不换角色：{body}");
    }

    // 展开真的留在了原来的位置：每片带孩子自己的 `（k/3）` 文本
    let instructions = wait_instructions(&seen, 3).await;
    for k in 1..=3 {
        let want = format!("筛第 k 份用例（{k}/3）");
        assert!(
            instructions.iter().any(|text| text == &want),
            "缺少 `{want}`：{instructions:?}"
        );
    }
    assert_eq!(
        wait_rows(&store, turn, 3).await.len(),
        3,
        "三片各一行 child"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_flattened_batch_over_four_is_refused_at_prepare_with_no_child_created() {
    let root = temp_root("prepare-cap");
    let ws = workspace(&root);
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, seen, runs) = service(&root, &store, 4);
    let turn = "turn:prepare-cap";
    tasks.begin_turn(turn, &ws, Some(32)).expect("the ledger");
    let ctx = prepare_context(&root, turn);
    let tool = spawn_tool(&tasks);

    // 3 + 2 = 5 children after expansion: the cap is counted on the expanded total.
    let mut arguments = batch_arguments();
    arguments["tasks"] = json!([
        {"roleId": "executor", "task": "筛第 k 份用例", "shards": 3},
        {"roleId": "reviewer", "task": "写材料 B", "shards": 2},
    ]);
    let error = tool
        .prepare(&arguments, &ctx)
        .expect_err("展平后 5 件，prepare 就要拒");
    assert!(error.message.contains('4'), "{}", error.message);
    assert!(
        error.message.contains('5'),
        "它要说清展平后是几件：{}",
        error.message
    );

    // prepare is the gate before any side effect: no row, no child, the runner never called.
    assert!(tasks.list(turn).is_empty(), "被拒的批次不许留下 child");
    assert!(store.task_children(turn).expect("read").is_empty());
    assert_eq!(runs.load(Ordering::SeqCst), 0, "被拒的批次不许起 child");
    assert!(seen.lock().expect("seen").is_empty());
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_single_shape_still_passes_prepare_and_keeps_its_refusals() {
    let root = temp_root("prepare-single");
    let ws = workspace(&root);
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, seen, _runs) = service(&root, &store, 4);
    let turn = "turn:prepare-single";
    tasks.begin_turn(turn, &ws, Some(32)).expect("the ledger");
    let ctx = prepare_context(&root, turn);
    let tool = spawn_tool(&tasks);

    let prepared = tool
        .prepare(
            &json!({"task": "读一下这个文件", "roleId": "executor"}),
            &ctx,
        )
        .expect("单任务照旧过 prepare");
    let execution = tool
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await;
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let body = tool_answer(&execution);
    assert!(body["taskId"].is_string(), "{body}");
    assert!(
        !body["childSessionId"]
            .as_str()
            .unwrap_or_default()
            .is_empty(),
        "单任务还是一条普通孩子：{body}"
    );
    assert!(body["kind"].is_null(), "单形状不是 batch：{body}");

    // 单形状自己的两道老校验没有被批量放宽
    let empty = tool
        .prepare(&json!({"task": "   "}), &ctx)
        .expect_err("空的 `task` 仍然要拒");
    assert!(
        empty.message.contains("cannot be empty"),
        "{}",
        empty.message
    );
    let model = tool
        .prepare(&json!({"task": "look", "model": "x"}), &ctx)
        .expect_err("`model` 仍然不是 spawn 参数");
    assert!(model.message.contains("model"), "{}", model.message);

    let rows = wait_rows(&store, turn, 1).await;
    assert_eq!(rows.len(), 1, "单任务一个 child：{rows:?}");
    assert_eq!(rows[0].role_id.as_deref(), Some("planner"));
    let instructions = wait_instructions(&seen, 1).await;
    assert_eq!(instructions, vec!["读一下这个文件".to_string()]);
}

// ---------------------------------------------------------------------------
// ② the service runs the batch in order and records it
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_batch_of_two_roles_starts_both_and_keeps_the_input_order() {
    let root = temp_root("order");
    let ws = workspace(&root);
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, _seen, _runs) = service(&root, &store, 4);
    let parent = scope("turn:batch", &ws);

    let outcome = tasks
        .spawn_batch(
            &parent,
            BatchRequest {
                shared: shared(),
                items: vec![item("executor", "写材料 A"), item("reviewer", "写材料 B")],
            },
        )
        .await;
    assert!(outcome.refusal.is_none(), "{outcome:?}");
    assert_eq!(outcome.items.len(), 2, "每个输入项都要有一条结果");
    assert_eq!(outcome.items[0].role_id, "executor");
    assert_eq!(outcome.items[1].role_id, "reviewer");
    for entry in &outcome.items {
        assert!(entry.started, "{entry:?}");
        assert!(entry.task_id.is_some(), "{entry:?}");
        assert!(entry.error.is_none(), "{entry:?}");
    }
    assert_ne!(
        outcome.items[0].task_id, outcome.items[1].task_id,
        "两个 child 不能是同一个任务"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_preflight_refusal_leaves_no_row_and_no_child() {
    let root = temp_root("preflight");
    let ws = workspace(&root);
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, _seen, runs) = service(&root, &store, 4);
    let parent = scope("turn:refused", &ws);

    let outcome = tasks
        .spawn_batch(
            &parent,
            BatchRequest {
                shared: shared(),
                items: vec![item("executor", "同一件事"), item("executor", "同一件事")],
            },
        )
        .await;
    assert!(
        outcome.refusal.is_some(),
        "重复的 role+task 必须在副作用之前被拒：{outcome:?}"
    );
    assert!(
        outcome.items.is_empty(),
        "被拒的批次不产生逐项记录：{outcome:?}"
    );
    assert_eq!(runs.load(Ordering::SeqCst), 0, "被拒的批次不许起 child");
    assert!(store
        .task_children("turn:refused")
        .expect("read")
        .is_empty());
    assert!(tasks.list("turn:refused").is_empty());

    // 未知角色同样在副作用之前被拒（F2 的判据在批量里一样生效）
    let refused = tasks
        .spawn_batch(
            &parent,
            BatchRequest {
                shared: shared(),
                items: vec![item("nobody", "写材料 A"), item("executor", "写材料 B")],
            },
        )
        .await;
    assert!(
        refused
            .refusal
            .as_deref()
            .is_some_and(|text| text.contains("nobody")),
        "{refused:?}"
    );
    assert!(store
        .task_children("turn:refused")
        .expect("read")
        .is_empty());
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_batch_beyond_the_cap_starts_what_it_can_and_names_the_rest() {
    let root = temp_root("cap");
    let ws = workspace(&root);
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    // 上限 1 + 批量 2：第二项**排队**（F3 Task 2 把"超上限即拒"换成了有界 FIFO）。
    // 它仍然有真实 id、仍然不是失败——只是还没轮到它。
    let (tasks, _seen, _runs) = service(&root, &store, 1);
    let parent = scope("turn:cap", &ws);

    let outcome = tasks
        .spawn_batch(
            &parent,
            BatchRequest {
                shared: shared(),
                items: vec![item("executor", "写材料 A"), item("reviewer", "写材料 B")],
            },
        )
        .await;
    assert!(outcome.refusal.is_none(), "预检过了，就不该整体拒绝");
    assert_eq!(outcome.items.len(), 2);
    assert!(outcome.items[0].started, "{:?}", outcome.items[0]);
    assert!(!outcome.items[1].started, "{:?}", outcome.items[1]);
    assert!(
        outcome.items[1].queued,
        "超上限的那一项应当是 queued：{:?}",
        outcome.items[1]
    );
    assert!(
        outcome.items[1].error.is_none(),
        "排队不是失败：{:?}",
        outcome.items[1]
    );
    let queued_id = outcome.items[1]
        .task_id
        .clone()
        .expect("排队的孩子也有真实 id");
    assert_eq!(
        tasks.child(&queued_id).map(|child| child.phase),
        Some(ChildPhase::Queued)
    );
    assert_eq!(outcome.items[1].index, 1, "顺序就是输入顺序");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_durable_row_carries_the_brief_so_a_restart_can_read_it() {
    let root = temp_root("brief-row");
    let ws = workspace(&root);
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, _seen, _runs) = service_with(&root, &store, 4, false);
    let parent = scope("turn:brief", &ws);

    let outcome = tasks
        .spawn_batch(
            &parent,
            BatchRequest {
                shared: shared(),
                items: vec![item("executor", "写材料 A"), item("reviewer", "写材料 B")],
            },
        )
        .await;
    let task_id = outcome.items[0].task_id.clone().expect("started");

    // 让两个 child 收口，再放开库（store 的租约是每个句柄的），这样下面的"重启"是真的
    // 重开一份库去读，而不是复用同一个句柄。
    for _ in 0..200 {
        let rows = store.task_children("turn:brief").expect("rows");
        if !rows.is_empty()
            && rows
                .iter()
                .all(|row| row.state != "running" && row.state != "spawned")
        {
            break;
        }
        tokio::time::sleep(std::time::Duration::from_millis(10)).await;
    }
    drop(tasks);
    drop(store);

    // 重启 = 新开一份库读同一份文件
    let reopened = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:batch",
        "instance:batch-2",
        1,
    ))
    .expect("store reopens");
    let rows = reopened.task_children("turn:brief").expect("rows");
    let row = rows
        .iter()
        .find(|row| row.task_id == task_id)
        .expect("这一胎的行还在");
    let brief = row.brief.clone().expect("durable brief");
    let parsed: ChildBrief = serde_json::from_str(&brief).expect("brief is JSON");
    assert_eq!(parsed.goal, shared().goal);
    assert_eq!(parsed.constraints, shared().constraints);
    assert_eq!(parsed.acceptance, shared().acceptance);
}

// ---------------------------------------------------------------------------
// ③ the child is told the brief
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_child_section_states_goal_constraints_acceptance_and_points_at_the_parent() {
    let root = temp_root("section");
    let ws = workspace(&root);
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, seen, _runs) = service(&root, &store, 4);
    let parent = scope("turn:section", &ws);

    tasks
        .spawn_batch(
            &parent,
            BatchRequest {
                shared: shared(),
                items: vec![item("executor", "写材料 A"), item("reviewer", "写材料 B")],
            },
        )
        .await;
    // 两胎都跑完了，各自拿到同一份 brief
    for _ in 0..50 {
        if seen.lock().expect("seen").len() >= 2 {
            break;
        }
        tokio::time::sleep(std::time::Duration::from_millis(20)).await;
    }
    let contexts = seen.lock().expect("seen").clone();
    assert!(!contexts.is_empty(), "至少一胎要真的跑起来");
    let section = child_system_section(&contexts[0]);

    assert!(
        section.contains("把这次评审的结论整理成两份材料"),
        "{section}"
    );
    assert!(section.contains("不要改 public API"), "{section}");
    assert!(section.contains("两份材料都能被独立复现"), "{section}");
    assert!(
        contexts[0]
            .brief
            .as_ref()
            .is_some_and(|brief| brief.goal == shared().goal),
        "上下文本体也要带着 brief"
    );
    assert!(
        section.contains("do not ask the user"),
        "必须明说不能直接问用户：{section}"
    );
    assert!(section.contains("parent"), "缺口交给父：{section}");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_single_spawn_records_no_brief_and_keeps_its_receipt() {
    let root = temp_root("single");
    let ws = workspace(&root);
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, seen, _runs) = service(&root, &store, 4);
    let parent = scope("turn:single", &ws);

    let request = SpawnRequest {
        task: "读一下这个文件".to_string(),
        workspace_mode: WorkspaceMode::IsolatedWrite,
        allowed_paths: Vec::new(),
        budget: TaskBudget::requests(1),
        deadline_ms: None,
        role_id: Some("executor".to_string()),
        detach: false,
        origin: Default::default(),
    };
    let receipt = tasks.spawn(&parent, request).await.expect("single spawn");
    assert!(
        matches!(receipt.status.as_str(), "spawned" | "running"),
        "单任务的回执仍是既有形状：{}",
        receipt.status
    );
    let rows = store.task_children("turn:single").expect("rows");
    assert_eq!(rows.len(), 1);
    assert!(
        rows[0].brief.is_none(),
        "单任务没有 brief，旧行也不多一格内容"
    );
    for _ in 0..50 {
        if !seen.lock().expect("seen").is_empty() {
            break;
        }
        tokio::time::sleep(std::time::Duration::from_millis(20)).await;
    }
    let contexts = seen.lock().expect("seen").clone();
    if let Some(ctx) = contexts.first() {
        let section = child_system_section(ctx);
        assert!(
            !section.contains("shared goal"),
            "单任务不该凭空得到一段共同目标：{section}"
        );
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn every_item_of_a_batch_shares_one_goal_but_narrows_its_own_part() {
    let root = temp_root("narrow");
    let ws = workspace(&root);
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, _seen, _runs) = service(&root, &store, 4);
    let parent = scope("turn:narrow", &ws);

    let mut second = item("reviewer", "写材料 B");
    second.brief = ChildBrief {
        goal: String::new(),
        constraints: vec!["B 不超过一页".to_string()],
        acceptance: vec!["B 引用了 A".to_string()],
    };
    tasks
        .spawn_batch(
            &parent,
            BatchRequest {
                shared: shared(),
                items: vec![item("executor", "写材料 A"), second],
            },
        )
        .await;
    let rows = store.task_children("turn:narrow").expect("rows");
    let briefs: Vec<ChildBrief> = rows
        .iter()
        .filter_map(|row| row.brief.as_deref())
        .map(|text| serde_json::from_str(text).expect("brief json"))
        .collect();
    assert_eq!(briefs.len(), 2);
    for brief in &briefs {
        assert_eq!(brief.goal, shared().goal, "共同目标每一项都有");
        assert!(brief.constraints.contains(&"不要改 public API".to_string()));
    }
    // 第二项自己的收窄追加在共同约束之后（而且不会变成第二个 goal）
    assert!(briefs
        .iter()
        .any(|brief| brief.constraints.contains(&"B 不超过一页".to_string())));
    assert!(briefs.iter().all(|brief| brief.goal == shared().goal));
}

// ---------------------------------------------------------------------------
// ④ 复审：落盘失败不许留下"活着的"孩子（F3 Task 1 复审 Important）
// ---------------------------------------------------------------------------

/// Break the **durable** write for real: take the table the spawn row goes into out of reach.
///
/// Renamed rather than dropped, so restoring it is exact (the schema is the store's own, not a
/// copy written by this test) and the "broken" state is a genuine sqlite refusal — no test-only
/// hook in the service, and the error goes through its own `TaskError::Store` path.
fn break_the_task_table(root: &Path) {
    let database = root.join("store").join("harness.sqlite3");
    let connection = rusqlite::Connection::open(database).expect("open the store file");
    connection
        .execute_batch("ALTER TABLE task_children RENAME TO task_children_unreachable")
        .expect("the table is moved out of reach");
}

fn restore_the_task_table(root: &Path) {
    let database = root.join("store").join("harness.sqlite3");
    let connection = rusqlite::Connection::open(database).expect("open the store file");
    connection
        .execute_batch("ALTER TABLE task_children_unreachable RENAME TO task_children")
        .expect("the table is restored");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_store_failure_leaves_no_child_no_event_no_reservation_and_no_runner() {
    let root = temp_root("store-fail");
    let ws = workspace(&root);
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    // The pool holds **2** requests: one reservation that is not given back and the last spawn
    // cannot be granted 2 any more.
    let runs = Arc::new(AtomicUsize::new(0));
    let seen: Seen = Arc::new(Mutex::new(Vec::new()));
    let runner: Arc<dyn ChildRunner> = Arc::new(Settle {
        runs: Arc::clone(&runs),
        seen: Arc::clone(&seen),
        hold: false,
    });
    let tasks =
        TaskService::new(TaskConfig::new(4), runner, root.join("tasks")).with_store(store.clone());
    let parent = scope("turn:store-fail", &ws);

    break_the_task_table(&root);

    let outcome = tasks
        .spawn_batch(
            &parent,
            BatchRequest {
                shared: shared(),
                items: vec![item("executor", "写材料 A"), item("reviewer", "写材料 B")],
            },
        )
        .await;
    assert!(
        outcome.refusal.is_none(),
        "预检是过的：失败发生在落盘那一步：{outcome:?}"
    );
    assert_eq!(outcome.items.len(), 2, "每一项都要有自己的回执");
    for entry in &outcome.items {
        assert!(!entry.started, "{entry:?}");
        assert!(entry.task_id.is_none(), "{entry:?}");
        let error = entry.error.clone().unwrap_or_default();
        assert!(
            !error.is_empty(),
            "不许静默：没起的那一项要说清为什么：{entry:?}"
        );
    }

    // ① 零 child：内存里没有那一胎
    assert!(
        tasks.list("turn:store-fail").is_empty(),
        "落盘失败却把 child 留在内存里：{:?}",
        tasks.list("turn:store-fail")
    );
    // ② 零 Spawned 事件：事件流里没有"起过"这条事实
    assert!(
        tasks.events("turn:store-fail").is_empty(),
        "落盘失败却留下了 Spawned 事件：{:?}",
        tasks.events("turn:store-fail")
    );
    // ③ 零 runner：子从来没被跑过
    assert_eq!(
        runs.load(Ordering::SeqCst),
        0,
        "从未开始的 child 不许跑 runner"
    );
    assert!(seen.lock().expect("seen").is_empty());
    // ④ 零预留：表修好后，同一次父回合还能拿到完整的 2 个请求
    restore_the_task_table(&root);
    let receipt = tasks
        .spawn(
            &parent,
            SpawnRequest {
                task: "写材料 C".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: TaskBudget::requests(2),
                deadline_ms: None,
                role_id: Some("executor".to_string()),
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("表修好之后这一胎能起");
    assert_eq!(
        receipt.granted_requests, 2,
        "失败的两次预留没退：预算池被吃掉了"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_store_failure_takes_the_isolated_snapshot_it_created_with_it() {
    let root = temp_root("store-fail-snapshot");
    let ws = workspace(&root);
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, _seen, _runs) = service_with(&root, &store, 4, false);
    let parent = scope("turn:snapshot-fail", &ws);

    break_the_task_table(&root);
    let mut written = item("executor", "改材料 A");
    written.request.workspace_mode = WorkspaceMode::IsolatedWrite;
    written.request.allowed_paths = vec!["src".to_string()];
    let outcome = tasks
        .spawn_batch(
            &parent,
            BatchRequest {
                shared: shared(),
                items: vec![written, item("reviewer", "写材料 B")],
            },
        )
        .await;
    assert!(
        outcome.items.iter().all(|entry| !entry.started),
        "{outcome:?}"
    );

    // 快照目录是 `child_workspace(...)` 那一份；一胎都没起来，那里不该留下目录。
    let children = root.join("children");
    let leftovers: Vec<String> = std::fs::read_dir(&children)
        .map(|entries| {
            entries
                .filter_map(|entry| entry.ok())
                .map(|entry| entry.file_name().to_string_lossy().to_string())
                .collect()
        })
        .unwrap_or_default();
    assert!(
        leftovers.is_empty(),
        "没起成的 child 留下了快照目录：{leftovers:?}"
    );
}

// ---------------------------------------------------------------------------
// ⑤ 复审：brief 里的数组必须全是字符串（F3 Task 1 复审 Minor）
// ---------------------------------------------------------------------------

#[test]
fn a_non_string_in_the_shared_brief_is_refused_before_anything_runs() {
    let root = temp_root("brief-types");
    let ctx = tool_context(&root);

    let mut numbers = batch_arguments();
    numbers["shared"]["constraints"] = json!(["不要改 public API", 7]);
    let error = spawn_shape(&numbers, &ctx).expect_err("数组里混进数字要被拒");
    assert!(
        error.message.contains("constraints"),
        "拒绝要点名那个字段：{}",
        error.message
    );

    let mut object = batch_arguments();
    object["shared"]["acceptance"] = json!([{"ok": true}]);
    let error = spawn_shape(&object, &ctx).expect_err("对象不是一句话");
    assert!(error.message.contains("acceptance"), "{}", error.message);

    let mut not_a_list = batch_arguments();
    not_a_list["shared"]["constraints"] = json!("不要改 public API");
    let error = spawn_shape(&not_a_list, &ctx).expect_err("字符串不是数组");
    assert!(error.message.contains("constraints"), "{}", error.message);
}

#[test]
fn a_non_string_in_one_items_narrowing_is_refused() {
    let root = temp_root("item-types");
    let ctx = tool_context(&root);
    let mut arguments = batch_arguments();
    arguments["tasks"][0]["acceptance"] = json!(["A 里有结论", null]);
    let error = spawn_shape(&arguments, &ctx).expect_err("null 不是一句话");
    assert!(error.message.contains("acceptance"), "{}", error.message);
    assert!(
        error.message.contains("tasks[0]"),
        "拒绝要点名是哪一项：{}",
        error.message
    );
}

#[test]
fn the_old_single_spawn_fields_keep_their_reader() {
    // 不许顺手收紧无关的旧字段：`allowedPaths` 是老契约，这一批不动它的读法。
    let root = temp_root("old-fields");
    let ctx = tool_context(&root);
    let arguments = json!({
        "task": "读一下这个文件",
        "allowedPaths": ["docs/a.md", 7],
    });
    let shape = spawn_shape(&arguments, &ctx).expect("旧字段的读法不变");
    let SpawnShape::Single(call) = shape else {
        panic!("单任务");
    };
    assert_eq!(call.allowed_paths, vec!["docs/a.md".to_string()]);
}

// ---------------------------------------------------------------------------
// ⑥ 复核：批量**顶层**也不许点模型（F3 Task 1 复核）
// ---------------------------------------------------------------------------

/// The five words that name a model or an endpoint. A single spawn refuses every one of them by
/// name; the batch used to refuse them only **inside** an item — so `{"shared":…,"tasks":[…],
/// "model":"x"}` parsed cleanly and that top-level `model` was silently ignored, leaving the
/// caller believing it chose a model while the children ran the roles' models.
#[test]
fn a_batch_refuses_a_model_at_the_top_level_the_same_way_an_item_does() {
    let root = temp_root("batch-model");
    let ctx = tool_context(&root);
    for forbidden in ["model", "modelId", "provider", "baseUrl", "connectionId"] {
        let mut top_level = batch_arguments();
        top_level[forbidden] = json!("x");
        let error = spawn_shape(&top_level, &ctx)
            .err()
            .unwrap_or_else(|| panic!("批量顶层的 `{forbidden}` 必须被拒（不拒就是静默忽略）"));
        assert!(
            error.message.contains(forbidden),
            "拒绝要点名那个参数：{}",
            error.message
        );
        assert!(
            error.message.contains("roleId"),
            "拒绝要指出正确做法：{}",
            error.message
        );

        // 项里那一层是同一条判据：两处都不许漏。
        let mut nested = batch_arguments();
        nested["tasks"][0][forbidden] = json!("x");
        let error = spawn_shape(&nested, &ctx)
            .err()
            .unwrap_or_else(|| panic!("项里的 `{forbidden}` 必须被拒"));
        assert!(
            error.message.contains(forbidden),
            "拒绝要点名那个参数：{}",
            error.message
        );
    }

    // 没有任何一个"点模型"的键时，批量照旧合法（这条是上面那些拒绝的对照）。
    assert!(spawn_shape(&batch_arguments(), &ctx).is_ok());
}

// ---------------------------------------------------------------------------
// ⑦ F3 Task 2：有界队列与按序补位
// ---------------------------------------------------------------------------

/// A runner whose children **start and then wait** until the test releases that one by name.
///
/// No fixed sleeps in the assertions: "has it started?" is answered by the queue's own state
/// (`tasks.child(id).phase`) and "let it finish" is a real signal, so the tests describe order
/// and admission, not a race with a timer.
/// instruction -> the sender that lets that one child finish.
type Waiters = Arc<Mutex<std::collections::HashMap<String, tokio::sync::oneshot::Sender<()>>>>;

/// What a gated child needs to start and to be released: the start log, the release senders, and
/// the contexts it was handed (what a resume is judged on).
type Gate = (Arc<Mutex<Vec<String>>>, Waiters, Seen);

struct GateRunner {
    started: Arc<Mutex<Vec<String>>>,
    waiting: Waiters,
    /// What `pin` was handed for every child, in start order: the execution target the service
    /// asked the runner to build (that is where a resume must show the frozen snapshot).
    facts: Arc<Mutex<Vec<ChildSpawnFacts>>>,
    /// Every child context the runner was handed, in start order: what the **child** got
    /// (session, branch, identity, brief, instruction), which is what a resume is judged on.
    contexts: Seen,
}

impl GateRunner {
    fn new() -> Arc<GateRunner> {
        Arc::new(GateRunner {
            started: Arc::new(Mutex::new(Vec::new())),
            waiting: Arc::new(Mutex::new(std::collections::HashMap::new())),
            contexts: Arc::new(Mutex::new(Vec::new())),
            facts: Arc::new(Mutex::new(Vec::new())),
        })
    }

    fn started(&self) -> Vec<String> {
        self.started.lock().expect("started").clone()
    }

    /// Let exactly that child settle.
    ///
    /// Waits for the child to have **started** first (a start is asynchronous), then sends the
    /// release. Panics after a bounded wait: "it never started" is a test bug, not a flake.
    async fn release(&self, instruction: &str) {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
        loop {
            if let Some(sender) = self.waiting.lock().expect("waiting").remove(instruction) {
                let _ = sender.send(());
                return;
            }
            assert!(
                std::time::Instant::now() < deadline,
                "`{instruction}` never started: {:?}",
                self.started()
            );
            tokio::task::yield_now().await;
            tokio::time::sleep(std::time::Duration::from_millis(2)).await;
        }
    }
}

impl ChildRunner for GateRunner {
    fn run(&self, ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async move { settle_after_gate(ctx, None).await })
    }

    fn pin(&self, facts: &ChildSpawnFacts) -> Result<Option<Box<dyn ChildPlan>>, TaskError> {
        self.facts.lock().expect("facts").push(facts.clone());
        Ok(Some(Box::new(GatePlan {
            started: Arc::clone(&self.started),
            waiting: Arc::clone(&self.waiting),
            contexts: Arc::clone(&self.contexts),
        })))
    }
}

struct GatePlan {
    started: Arc<Mutex<Vec<String>>>,
    waiting: Waiters,
    contexts: Seen,
}

impl ChildPlan for GatePlan {
    fn identity(&self) -> Option<ChildIdentity> {
        Some(ChildIdentity {
            provider: "test-provider".to_string(),
            model_id: "work-model".to_string(),
            connection_id: Some("conn:work".to_string()),
            protocol: Some("anthropic_messages".to_string()),
        })
    }

    fn into_run(
        self: Box<Self>,
        ctx: ChildRunContext,
        _cancel: CancelToken,
    ) -> BoxFut<'static, ChildRunOutcome> {
        Box::pin(settle_after_gate(
            ctx,
            Some((self.started, self.waiting, self.contexts)),
        ))
    }
}

async fn settle_after_gate(ctx: ChildRunContext, gate: Option<Gate>) -> ChildRunOutcome {
    match gate {
        Some((started, waiting, contexts)) => {
            let (tx, rx) = tokio::sync::oneshot::channel();
            // Publish `started` and `waiting` before `contexts`: `wait_contexts` returns as
            // soon as it observes the context, and callers immediately inspect `started()`.
            started
                .lock()
                .expect("started")
                .push(ctx.instruction.clone());
            waiting
                .lock()
                .expect("waiting")
                .insert(ctx.instruction.clone(), tx);
            contexts.lock().expect("contexts").push(ctx);
            let _ = rx.await;
            settled()
        }
        None => settled(),
    }
}

fn gated_service(root: &Path, store: &Store, cap: usize) -> (Arc<TaskService>, Arc<GateRunner>) {
    let gate = GateRunner::new();
    let runner: Arc<dyn ChildRunner> = Arc::clone(&gate) as Arc<dyn ChildRunner>;
    let service = TaskService::new(TaskConfig::new(cap), runner, root.join("tasks"))
        .with_store(store.clone());
    (service, gate)
}

/// Wait for a phase **by observing the queue's own state** (bounded, no fixed delay that the
/// assertion depends on).
async fn wait_phase(tasks: &Arc<TaskService>, task_id: &str, want: ChildPhase) {
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
    loop {
        if let Some(child) = tasks.child(task_id) {
            if child.phase == want {
                return;
            }
        }
        assert!(
            std::time::Instant::now() < deadline,
            "task {task_id} never reached {:?}: {:?}",
            want,
            tasks.child(task_id).map(|child| child.phase)
        );
        tokio::task::yield_now().await;
        tokio::time::sleep(std::time::Duration::from_millis(2)).await;
    }
}

fn four_items() -> Vec<BatchItemRequest> {
    let mut items = vec![
        item("executor", "写材料 A"),
        item("reviewer", "写材料 B"),
        item("planner", "写材料 C"),
        item("executor", "写材料 D"),
    ];
    // The two isolated-write jobs need disjoint paths; an empty allowlist claims the whole
    // workspace and the service preflight now refuses that overlap just like the tool does.
    for (index, entry) in items.iter_mut().enumerate() {
        if entry.request.workspace_mode == WorkspaceMode::IsolatedWrite {
            entry.request.allowed_paths = vec![format!("material-{index}.md")];
        }
    }
    items
}

async fn batch_of_four(
    root: &Path,
    store: &Store,
    cap: usize,
) -> (Vec<BatchItemOutcome>, Arc<TaskService>, Arc<GateRunner>) {
    let (tasks, gate) = gated_service(root, store, cap);
    let ws = workspace(root);
    let parent = scope("turn:queue", &ws);
    let outcome = tasks
        .spawn_batch(
            &parent,
            BatchRequest {
                shared: shared(),
                items: four_items(),
            },
        )
        .await;
    (outcome.items, tasks, gate)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_batch_fills_the_cap_and_queues_the_rest_in_order() {
    let root = temp_root("queue-fill");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (items, tasks, gate) = batch_of_four(&root, &store, 2).await;

    assert_eq!(items.len(), 4);
    for entry in &items[..2] {
        assert!(
            entry.started && !entry.queued,
            "前两个应当直接开跑：{entry:?}"
        );
        assert!(entry.error.is_none());
    }
    for entry in &items[2..] {
        assert!(!entry.started, "cap 已满：第三个不许直接开跑：{entry:?}");
        assert!(
            entry.queued,
            "cap 已满：第三个应当是 queued 而不是 not_started：{entry:?}"
        );
        assert!(entry.error.is_none(), "排队不是失败：{entry:?}");
        assert!(entry.task_id.is_some(), "排队的孩子也有真实 id：{entry:?}");
    }
    // runner 只被叫过两次：排队的那两个一行都没跑
    assert_eq!(gate.started(), vec!["写材料 A", "写材料 B"]);
    // 屏上的事实：两个 Running、两个 Queued
    for entry in &items[..2] {
        wait_phase(
            &tasks,
            entry.task_id.as_deref().unwrap(),
            ChildPhase::Running,
        )
        .await;
    }
    for entry in &items[2..] {
        let child = tasks
            .child(entry.task_id.as_deref().unwrap())
            .expect("child");
        assert_eq!(child.phase, ChildPhase::Queued, "{child:?}");
        // 排队的孩子不占预算
        assert_eq!(
            child.reserved_requests, 0,
            "排队的孩子不该预占预算：{child:?}"
        );
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_freed_slot_admits_the_next_queued_child_and_the_one_behind_waits() {
    let root = temp_root("queue-admit");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (items, tasks, gate) = batch_of_four(&root, &store, 2).await;
    let third = items[2].task_id.clone().unwrap();
    let fourth = items[3].task_id.clone().unwrap();

    gate.release("写材料 A").await;
    wait_phase(&tasks, &third, ChildPhase::Running).await;
    assert_eq!(
        tasks.child(&fourth).map(|child| child.phase),
        Some(ChildPhase::Queued),
        "补位只补一个：第四个仍然要等"
    );
    // 准入先落地（phase 已经是 Running），承载它的那次运行才被轮询到 —— runner 的记录写在
    // 运行的内部。等队列承诺的那次启动真的到达 runner，再判它被叫到的顺序。
    wait_contexts(&gate, 3).await;
    assert_eq!(gate.started(), vec!["写材料 A", "写材料 B", "写材料 C"]);

    gate.release("写材料 B").await;
    wait_phase(&tasks, &fourth, ChildPhase::Running).await;
    assert_eq!(
        gate.started(),
        vec!["写材料 A", "写材料 B", "写材料 C", "写材料 D"]
    );

    gate.release("写材料 C").await;
    gate.release("写材料 D").await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn out_of_order_settlement_does_not_reorder_the_queue() {
    let root = temp_root("queue-order");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (items, tasks, gate) = batch_of_four(&root, &store, 2).await;
    let third = items[2].task_id.clone().unwrap();
    let fourth = items[3].task_id.clone().unwrap();

    // 第二个先收口（乱序）：补位仍然是队列里的**第三个**，不是第四个
    gate.release("写材料 B").await;
    wait_phase(&tasks, &third, ChildPhase::Running).await;
    assert_eq!(
        tasks.child(&fourth).map(|child| child.phase),
        Some(ChildPhase::Queued)
    );
    // 再让第一个收口：第四个这时才补上
    gate.release("写材料 A").await;
    wait_phase(&tasks, &fourth, ChildPhase::Running).await;
    // 准入先落地（phase 已经是 Running），承载它的那次运行才被轮询到 —— runner 的启动记录
    // 写在运行的内部。等队列承诺的这次启动真的到达 runner，再判它被叫到的顺序；只等 phase
    // 会读到"准入到了、运行还没被轮询"的中间态。
    wait_contexts(&gate, 4).await;
    assert_eq!(
        gate.started(),
        vec!["写材料 A", "写材料 B", "写材料 C", "写材料 D"]
    );

    gate.release("写材料 C").await;
    gate.release("写材料 D").await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn cancelling_a_queued_child_settles_it_without_running_it() {
    let root = temp_root("queue-cancel-one");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (items, tasks, gate) = batch_of_four(&root, &store, 2).await;
    let parent = scope("turn:queue", &workspace(&root));
    let third = items[2].task_id.clone().unwrap();
    let fourth = items[3].task_id.clone().unwrap();

    let outcome = tasks
        .cancel_child(
            "turn:queue",
            &parent.parent_session_id,
            &fourth,
            "user stop",
        )
        .await
        .expect("cancelling a queued child is accepted");
    assert!(outcome.accepted && outcome.settled, "{outcome:?}");
    assert_eq!(outcome.phase_before, "queued");
    assert_eq!(outcome.phase, "settled");
    let result = tasks.read(&fourth).expect("a result is recorded");
    assert_eq!(result.kind, ResultKind::Cancelled, "{result:?}");
    assert!(
        result.summary.contains("not started") || result.summary.contains("had not started"),
        "排队里被停的孩子要如实说它没开始：{}",
        result.summary
    );

    // 它从没跑过，也不该因此补位：第一个收口后补的是**第三个**
    assert_eq!(gate.started(), vec!["写材料 A", "写材料 B"]);
    gate.release("写材料 A").await;
    wait_phase(&tasks, &third, ChildPhase::Running).await;
    // 准入先落地（phase 已经是 Running），承载它的那次运行才被轮询到 —— runner 的记录写在
    // 运行的内部。等这次启动真的到达 runner，再判它被叫到的顺序。
    wait_contexts(&gate, 3).await;
    assert_eq!(gate.started(), vec!["写材料 A", "写材料 B", "写材料 C"]);

    gate.release("写材料 B").await;
    gate.release("写材料 C").await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn stopping_the_parent_settles_running_and_queued_children() {
    let root = temp_root("queue-parent-stop");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (items, tasks, _gate) = batch_of_four(&root, &store, 2).await;
    let queued: Vec<String> = items[2..]
        .iter()
        .map(|entry| entry.task_id.clone().unwrap())
        .collect();

    let report = tasks
        .finish_parent("turn:queue", ParentFinish::CancelRemaining)
        .await
        .expect("the parent stop is accepted");
    // 替身 runner 故意不理取消 token（它等的是测试的放行），所以正在跑的两胎在 idle
    // drain 之后如实落为 `pending`，保持非终态、不伪造 cancelled，quiescent 为 false。
    assert!(!report.quiescent, "{report:?}");
    let running: Vec<String> = items[..2]
        .iter()
        .map(|entry| entry.task_id.clone().unwrap())
        .collect();
    assert_eq!(report.pending, running, "{report:?}");
    for task_id in &running {
        let child = tasks.child(task_id).expect("child");
        assert_eq!(
            child.phase,
            ChildPhase::Running,
            "没有真的停下来的孩子保持非终态：{child:?}"
        );
        assert!(child.result.is_none(), "不伪造 cancelled 结果：{child:?}");
    }
    // 排队的那两个的真实结局是"没开始"，不是"失败"
    for task_id in &queued {
        let result = tasks.read(task_id).expect("a result is recorded");
        assert_eq!(result.kind, ResultKind::Cancelled, "{result:?}");
        assert!(
            result.summary.contains("had not started"),
            "{}",
            result.summary
        );
    }
    // 放行后它们才真正收口：pending 是"未证明停止"，不是"已被取消"。
    _gate.release("写材料 A").await;
    _gate.release("写材料 B").await;
    wait_phase(&tasks, &running[0], ChildPhase::Settled).await;
    wait_phase(&tasks, &running[1], ChildPhase::Settled).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_smaller_cap_stops_admission_but_never_kills_a_running_child() {
    let root = temp_root("queue-cap");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (items, tasks, gate) = batch_of_four(&root, &store, 2).await;
    let third = items[2].task_id.clone().unwrap();

    // 运行中把 cap 调到 1：写的是**真实的执行文档**（`child_cap()` 每次补位都重读它），
    // 绕过配置服务的整份文档校验——这一条只关心 `taskChildren` 这一个事实。
    let current = store
        .config_get(EXECUTION_NAMESPACE)
        .expect("read execution")
        .map(|row| row.revision);
    store
        .config_patch(pet_store::ConfigPatchRequest {
            namespace: EXECUTION_NAMESPACE.to_string(),
            expected_revision: current,
            document: json!({"taskChildren": 1}),
            fingerprint: json!({"test": "cap-lowered"}),
            mutation_id: format!("mutation:cap-{}", pet_kernel::time::now_epoch_millis()),
            activation: pet_store::Activation::Applied,
        })
        .expect("the cap is saved");

    // 活着的两个照跑（cap 是"开工前的闸门"，不是"杀死开关"）
    for entry in &items[..2] {
        assert_eq!(
            tasks
                .child(entry.task_id.as_deref().unwrap())
                .map(|child| child.phase),
            Some(ChildPhase::Running)
        );
    }
    // 让一个收口：现在 running = 1 = cap，第三个**不该**被放进来
    gate.release("写材料 A").await;
    let deadline = std::time::Instant::now() + std::time::Duration::from_millis(300);
    while std::time::Instant::now() < deadline {
        tokio::time::sleep(std::time::Duration::from_millis(10)).await;
    }
    assert_eq!(
        tasks.child(&third).map(|child| child.phase),
        Some(ChildPhase::Queued),
        "cap 已经降到 1，剩下那一个还在跑，队列第三个不该被放进来"
    );
    // 再把最后那个也收口：这时才有空位，第三个被放进来
    gate.release("写材料 B").await;
    wait_phase(&tasks, &third, ChildPhase::Running).await;
    gate.release("写材料 C").await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_queued_row_restarts_as_an_explicit_not_started_terminal() {
    // 重启 = 一个新的进程遇到上一进程留下的库。这里直接写一行 `state: "queued"` 来代表
    // "上个进程把它排上队、然后就没了"——用内存里的队列去模拟重启会先撞上库租约，而那件
    // 事（同进程里重开一份库）本来也不是重启。
    let root = temp_root("queue-restart");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let task_id = "task:reset-0001".to_string();
    store
        .task_record_spawn(pet_store::TaskChildRow {
            task_id: task_id.clone(),
            parent_turn_id: "turn:restart".to_string(),
            parent_session_id: "session:parent".to_string(),
            child_session_id: "session:parent::child".to_string(),
            workspace_mode: "read_only".to_string(),
            allowed_paths: Vec::new(),
            reserved_requests: 0,
            state: "queued".to_string(),
            created_at: "2026-11-22T00:00:00.000Z".to_string(),
            updated_at: "2026-11-22T00:00:00.000Z".to_string(),
            role_id: Some("executor".to_string()),
            role_name: Some("executor".to_string()),
            role_kind: Some("executor".to_string()),
            role_model_connection_id: None,
            role_model_id: None,
            model_provider: None,
            model_connection_id: None,
            model_id: None,
            model_protocol: None,
            config_revision: None,
            brief: None,
            exec_snapshot: None,
            wall_clock_ms: None,
            tool_time_ms: None,
            detached: false,
            origin: None,
        })
        .expect("the queued row is written");

    let (tasks, gate) = gated_service(&root, &store, 2);
    let report = tasks.reconcile_after_restart();
    assert!(
        report.unknown.is_empty(),
        "排队的孩子从没跑过，不该被算成 unknown：{report:?}"
    );
    assert_eq!(
        report.not_started,
        vec![task_id.clone()],
        "队列遗留要点名报成 not-started：{report:?}"
    );
    assert!(
        gate.started().is_empty(),
        "重启不许自己执行任何一胎：{:?}",
        gate.started()
    );
    assert!(
        tasks.list("turn:restart").is_empty(),
        "重启不会替上一进程排队的孩子补位（没有父回合在等它）"
    );
    // 没人会再来放行它，所以它必须落到一个明确终态：settled + cancelled + "没开始过"。
    // 一行永远 queued 的记录等于库里在宣称"活还等着来"。
    let rows = store.task_children("turn:restart").expect("rows");
    let row = rows.iter().find(|row| row.task_id == task_id).expect("row");
    assert_eq!(
        row.state, "settled",
        "排队遗留必须有终态，不能继续 queued：{row:?}"
    );
    assert_eq!(row.reserved_requests, 0, "没开始就没花预算");
    let results = store.task_results("turn:restart").expect("results");
    let recorded = results
        .iter()
        .find(|result| result.task_id == task_id)
        .unwrap_or_else(|| panic!("排队遗留要写下它从没开始过：{results:?}"));
    assert_eq!(
        recorded.kind, "cancelled",
        "没跑过 = cancelled（不是 unknown、不是 failed）：{recorded:?}"
    );
    assert!(
        recorded.summary.contains("not started") || recorded.summary.contains("never started"),
        "结果必须说清它从没开始过：{recorded:?}"
    );
    assert_eq!(recorded.requests_used, 0);
}

// ---------------------------------------------------------------------------
// ⑧ F3 Task 2：显式 resume（续跑同一胎，不换脑、不双跑、不绕 cap）
// ---------------------------------------------------------------------------

/// The contexts the gate runner was actually handed, in start order — so a resume can be checked
/// for what the **child** got (session, identity, brief, instruction), not for what a slot says.
fn gate_contexts(gate: &Arc<GateRunner>) -> Vec<ChildRunContext> {
    gate.contexts.lock().expect("contexts").clone()
}

/// Wait until the runner has been handed `want` children.
///
/// The slot's phase flips to `running` inside the service **before** the run task starts, so
/// "phase == Running" does not prove the runner saw anything yet; a resume is judged on what the
/// child was handed, so the wait has to be on that.
async fn wait_contexts(gate: &Arc<GateRunner>, want: usize) -> Vec<ChildRunContext> {
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
    loop {
        let contexts = gate_contexts(gate);
        if contexts.len() >= want {
            return contexts;
        }
        assert!(
            std::time::Instant::now() < deadline,
            "only {} child(ren) started, wanted {want}: {:?}",
            contexts.len(),
            gate.started()
        );
        tokio::task::yield_now().await;
        tokio::time::sleep(std::time::Duration::from_millis(2)).await;
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn resuming_a_finished_child_keeps_its_identity_and_takes_the_new_prompt() {
    let root = temp_root("resume-basic");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, gate) = gated_service(&root, &store, 2);
    let parent = scope("turn:resume", &workspace(&root));

    let receipt = tasks
        .spawn(
            &parent,
            SpawnRequest {
                task: "写材料 A".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: TaskBudget::requests(2),
                deadline_ms: None,
                role_id: Some("executor".to_string()),
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("spawned");
    let task_id = receipt.task_id.clone();
    gate.release("写材料 A").await;
    wait_phase(&tasks, &task_id, ChildPhase::Settled).await;
    let before = gate_contexts(&gate).remove(0);

    let resumed = tasks
        .resume_child(
            "turn:resume",
            &parent.parent_session_id,
            &task_id,
            "再补一段结论",
        )
        .await
        .expect("a settled child can be resumed");
    assert_eq!(resumed.status, "running", "{resumed:?}");
    assert_eq!(
        resumed.child_session_id, before.child_session_id,
        "resume 必须续用同一个 child session"
    );
    let contexts = wait_contexts(&gate, 2).await;
    let second = contexts.last().expect("the resumed run started");
    assert_eq!(
        second.instruction, "再补一段结论",
        "新 prompt 是这一轮的指令"
    );
    assert_eq!(second.child_session_id, before.child_session_id);
    assert_eq!(second.child_branch_id, before.child_branch_id, "分支不许换");
    assert_eq!(
        before.brief.as_ref().map(|brief| brief.goal.clone()),
        second.brief.as_ref().map(|brief| brief.goal.clone()),
        "durable brief 跟着一起续"
    );
    assert!(
        second.granted_requests >= 1,
        "预算账继续算：{}",
        second.granted_requests
    );
}

/// Waits for a child's **durable** row to reach `want` (the in-memory phase flips first, the row
/// is written after it).
async fn wait_row_state(store: &Store, turn: &str, task_id: &str, want: &str) {
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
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
            std::time::Instant::now() < deadline,
            "task {task_id} never reached `{want}`: {state:?}"
        );
        tokio::time::sleep(std::time::Duration::from_millis(5)).await;
    }
}

/// Two runs of one child are two **revisions**, and both stay readable.
///
/// A resume is a new run of the same child. Writing its outcome at the same revision as the first
/// run did not merely lose the new summary: the dedupe key swallowed it silently, so the record
/// said the child settled twice with one outcome — the second run's result was never in it.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_resumed_run_records_its_own_revision_and_the_first_run_stays_readable() {
    let root = temp_root("run-generation");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, gate) = gated_service(&root, &store, 2);
    let parent = scope("turn:gen", &workspace(&root));
    let receipt = tasks
        .spawn(
            &parent,
            SpawnRequest {
                task: "第一轮".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: TaskBudget::requests(2),
                deadline_ms: None,
                role_id: Some("executor".to_string()),
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("spawned");
    let task_id = receipt.task_id.clone();
    gate.release("第一轮").await;
    wait_phase(&tasks, &task_id, ChildPhase::Settled).await;
    wait_row_state(&store, "turn:gen", &task_id, "settled").await;

    let resumed = tasks
        .resume_child("turn:gen", &parent.parent_session_id, &task_id, "第二轮")
        .await
        .expect("a settled child can be resumed");
    assert_eq!(resumed.status, "running", "{resumed:?}");
    wait_contexts(&gate, 2).await;
    gate.release("第二轮").await;

    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
    let revisions = loop {
        let rows: Vec<u64> = store
            .task_results("turn:gen")
            .expect("results")
            .into_iter()
            .filter(|result| result.task_id == task_id)
            .map(|result| result.result_revision)
            .collect();
        if rows.len() >= 2 || std::time::Instant::now() >= deadline {
            break rows;
        }
        tokio::time::sleep(std::time::Duration::from_millis(5)).await;
    };
    assert_eq!(
        revisions,
        vec![1, 2],
        "每一轮一个 revision，两个都读得到（第二轮不许撞上第一轮的键）"
    );
    let rows = store.task_children("turn:gen").expect("rows");
    let row = rows
        .iter()
        .find(|row| row.task_id == task_id)
        .expect("the row");
    assert_eq!(row.state, "settled");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn resuming_a_child_that_is_still_running_is_refused() {
    let root = temp_root("resume-active");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, gate) = gated_service(&root, &store, 2);
    let parent = scope("turn:resume", &workspace(&root));
    let receipt = tasks
        .spawn(
            &parent,
            SpawnRequest {
                task: "写材料 A".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: TaskBudget::requests(2),
                deadline_ms: None,
                role_id: Some("executor".to_string()),
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("spawned");
    wait_phase(&tasks, &receipt.task_id, ChildPhase::Running).await;

    let error = tasks
        .resume_child(
            "turn:resume",
            &parent.parent_session_id,
            &receipt.task_id,
            "继续",
        )
        .await
        .expect_err("one job must not run twice");
    let text = error.to_string();
    assert!(text.contains("running"), "{text}");
    assert!(
        text.contains("twice") || text.contains("两次") || text.contains("不许"),
        "{text}"
    );
    // 它没有因为这次拒绝被重开或排队（先等这一胎真的交到 runner 手里：phase 比它早）
    wait_contexts(&gate, 1).await;
    assert_eq!(
        gate.started(),
        vec!["写材料 A"],
        "被拒的 resume 不许再起一次：{:?}",
        gate.started()
    );
    gate.release("写材料 A").await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn another_parent_or_session_cannot_resume_a_child() {
    let root = temp_root("resume-owner");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, gate) = gated_service(&root, &store, 2);
    let parent = scope("turn:resume", &workspace(&root));
    let receipt = tasks
        .spawn(
            &parent,
            SpawnRequest {
                task: "写材料 A".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: TaskBudget::requests(2),
                deadline_ms: None,
                role_id: Some("executor".to_string()),
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("spawned");
    gate.release("写材料 A").await;
    wait_phase(&tasks, &receipt.task_id, ChildPhase::Settled).await;

    // 另一个 session 同一 turn：拒绝（归属是 turn + session 一对）
    let error = tasks
        .resume_child(
            "turn:resume",
            "session:somebody-else",
            &receipt.task_id,
            "继续",
        )
        .await
        .expect_err("not your child");
    assert!(matches!(error, TaskError::NotYourChild { .. }), "{error:?}");

    // 另一个 turn：拒绝
    let error = tasks
        .resume_child(
            "turn:other",
            &parent.parent_session_id,
            &receipt.task_id,
            "继续",
        )
        .await
        .expect_err("not your turn");
    assert!(matches!(error, TaskError::NotYourChild { .. }), "{error:?}");
    assert_eq!(
        gate.started(),
        vec!["写材料 A"],
        "被拒的 resume 没跑任何东西"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_resume_over_the_cap_is_queued_and_starts_when_a_slot_frees() {
    let root = temp_root("resume-queue");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    // cap 1：先让 A 跑完，再让 B 占住唯一的槽，然后 resume A。
    let (tasks, gate) = gated_service(&root, &store, 1);
    let parent = scope("turn:resume", &workspace(&root));
    let first = tasks
        .spawn(
            &parent,
            SpawnRequest {
                task: "写材料 A".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: TaskBudget::requests(2),
                deadline_ms: None,
                role_id: Some("executor".to_string()),
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("A");
    gate.release("写材料 A").await;
    wait_phase(&tasks, &first.task_id, ChildPhase::Settled).await;
    let second = tasks
        .spawn(
            &parent,
            SpawnRequest {
                task: "写材料 B".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: TaskBudget::requests(2),
                deadline_ms: None,
                role_id: Some("reviewer".to_string()),
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("B");
    wait_phase(&tasks, &second.task_id, ChildPhase::Running).await;

    let resumed = tasks
        .resume_child(
            "turn:resume",
            &parent.parent_session_id,
            &first.task_id,
            "再补一段",
        )
        .await
        .expect("accepted");
    assert_eq!(
        resumed.status, "queued",
        "槽满了：resume 和别的开始一样排队，不绕 cap：{resumed:?}"
    );
    assert_eq!(
        tasks.child(&first.task_id).map(|child| child.phase),
        Some(ChildPhase::Queued)
    );
    // 空出一个槽之后它自己开始
    gate.release("写材料 B").await;
    wait_phase(&tasks, &first.task_id, ChildPhase::Running).await;
    wait_contexts(&gate, 3).await;
    assert_eq!(gate.started(), vec!["写材料 A", "写材料 B", "再补一段"]);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn an_unknown_child_from_a_previous_process_is_never_resumed() {
    let root = temp_root("resume-unknown");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, gate) = gated_service(&root, &store, 2);
    let parent = scope("turn:restart", &workspace(&root));
    // 上一进程留下的一行：state = unknown（重启时被杀在无法证明副作用的窗口里）
    store
        .task_record_spawn(pet_store::TaskChildRow {
            task_id: "task:gone-0001".to_string(),
            parent_turn_id: "turn:restart".to_string(),
            parent_session_id: parent.parent_session_id.clone(),
            child_session_id: "session:parent::gone".to_string(),
            workspace_mode: "read_only".to_string(),
            allowed_paths: Vec::new(),
            reserved_requests: 2,
            state: "unknown".to_string(),
            created_at: "2026-11-22T00:00:00.000Z".to_string(),
            updated_at: "2026-11-22T00:00:00.000Z".to_string(),
            role_id: Some("executor".to_string()),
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
            wall_clock_ms: None,
            tool_time_ms: None,
            detached: false,
            origin: None,
        })
        .expect("row");

    let error = tasks
        .resume_child(
            "turn:restart",
            &parent.parent_session_id,
            "task:gone-0001",
            "继续做完",
        )
        .await
        .expect_err("an unknown outcome is never re-run");
    let text = error.to_string();
    assert!(text.contains("unknown"), "{text}");
    assert!(
        text.contains("twice") || text.contains("cannot be resumed"),
        "{text}"
    );
    assert!(gate.started().is_empty(), "unknown 的孩子一行都不许跑");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_settled_row_with_a_snapshot_from_a_previous_process_says_why_it_cannot_resume() {
    let root = temp_root("resume-settled-restart");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    // 第一个进程：真的跑完一胎，行落到 settled，可执行快照留在行上。
    let (first, gate) = gated_service(&root, &store, 2);
    let parent = scope("turn:restart-settled", &workspace(&root));
    let receipt = first
        .spawn(
            &parent,
            SpawnRequest {
                task: "写材料 A".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: TaskBudget::requests(2),
                deadline_ms: None,
                role_id: Some("executor".to_string()),
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("spawn");
    gate.release("写材料 A").await;
    wait_phase(&first, &receipt.task_id, ChildPhase::Settled).await;
    drop(first);

    // 行上的事实：settled，而且快照是**可执行**的（协议、端点、两个上限都在）。
    let row = store
        .task_children("turn:restart-settled")
        .expect("rows")
        .into_iter()
        .find(|row| row.task_id == receipt.task_id)
        .expect("the child's row");
    assert_eq!(row.state, "settled");
    let snapshot: Value = serde_json::from_str(
        row.exec_snapshot
            .as_deref()
            .expect("the row carries a snapshot"),
    )
    .expect("snapshot json");
    for key in ["protocol", "baseUrl", "contextWindow", "maxOutputTokens"] {
        assert!(
            !snapshot[key].is_null(),
            "这一行必须带可执行快照，缺 {key}：{snapshot}"
        );
    }
    let reserved_before = row.reserved_requests;

    // 第二个进程：memory 里没有这一胎（重启），行还在、快照可用。原来的回答是"没有这个任务"，
    // 那是谎话——真正缺的是进程里的 slot。
    let (restarted, restarted_gate) = gated_service(&root, &store, 2);
    let error = restarted
        .resume_child(
            "turn:restart-settled",
            &parent.parent_session_id,
            &receipt.task_id,
            "再补一段结论",
        )
        .await
        .expect_err("a row whose live slot is gone cannot be resumed");
    assert!(
        matches!(error, TaskError::NotResumable { .. }),
        "重启后的这一胎不是不存在，只是续不上：{error:?}"
    );
    let text = error.to_string();
    assert!(
        text.contains("settled") && text.contains("does not hold"),
        "拒绝必须说清真正的原因（行还在、这个进程不持有它）：{text}"
    );
    // 拒绝发生在任何副作用之前：没有新请求，行与预算预留都没被改动。
    assert!(
        restarted_gate.started().is_empty(),
        "被拒的 resume 一行都不许跑"
    );
    assert_eq!(
        row_state(&store, "turn:restart-settled", &receipt.task_id),
        "settled",
        "拒绝不许改行"
    );
    let after = store
        .task_children("turn:restart-settled")
        .expect("rows")
        .into_iter()
        .find(|row| row.task_id == receipt.task_id)
        .expect("the child's row");
    assert_eq!(
        after.reserved_requests, reserved_before,
        "拒绝不许动预算预留"
    );
}

/// A durable **read** the store cannot answer is a storage failure, never "there is no such
/// task".
///
/// Astra (Important): `durable_row_of` folded every `task_children` error into `None`, so the
/// resume path answered a store that could not be read with the very sentence a genuinely
/// absent id gets. A caller told that stops looking for a child that is still in the record,
/// and the operator never learns the record was unreadable — a storage fault reported as a fact
/// about the child.
///
/// The fault is the record going out of reach (the table is moved, no test-only hook in the
/// service), so the row is still there and the *read* is what fails. Nothing may be started and
/// nothing may be rewritten; and with the record back, the same call must give the child's real
/// story — which is what proves the row was there all along.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_durable_read_the_store_cannot_answer_is_not_an_unknown_task() {
    let root = temp_root("resume-read-fail");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    // One real child, settled, with a usable snapshot on its row: exactly the row a resume
    // reaches for after a restart.
    let (first, gate) = gated_service(&root, &store, 2);
    let parent = scope("turn:read-fail", &workspace(&root));
    let receipt = first
        .spawn(
            &parent,
            SpawnRequest {
                task: "写材料 A".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: TaskBudget::requests(2),
                deadline_ms: None,
                role_id: Some("executor".to_string()),
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("spawn");
    gate.release("写材料 A").await;
    wait_phase(&first, &receipt.task_id, ChildPhase::Settled).await;
    drop(first);
    let reserved_before = store
        .task_children("turn:read-fail")
        .expect("rows")
        .into_iter()
        .find(|row| row.task_id == receipt.task_id)
        .expect("the child's row")
        .reserved_requests;

    // A second process that holds no slot for it, with the record out of reach.
    let (restarted, restarted_gate) = gated_service(&root, &store, 2);
    break_the_task_table(&root);
    let error = restarted
        .resume_child(
            "turn:read-fail",
            &parent.parent_session_id,
            &receipt.task_id,
            "再补一段结论",
        )
        .await
        .expect_err("a record that cannot be read must not be answered as a resume");
    restore_the_task_table(&root);

    assert!(
        !matches!(error, TaskError::UnknownTask(_)),
        "store 读失败不许被折叠成\"没有这个任务\"：{error:?}"
    );
    assert!(
        matches!(error, TaskError::StoreRead { .. }),
        "读失败必须原样报成 store 失败：{error:?}"
    );
    assert!(
        !matches!(error, TaskError::NotResumable { .. }),
        "读失败不是对这个孩子的判断，不许报成\"续不上\"：{error:?}"
    );
    let spoken = error.to_string();
    assert!(
        spoken.contains("could not be read"),
        "话要说清是记录读不到，而不是子任务不存在：{spoken}"
    );
    assert!(
        restarted_gate.started().is_empty(),
        "读失败不许启动任何一胎"
    );

    // The row is exactly what the first process left it as: same state, same reservation, the
    // one result it settled with. A read that failed proves nothing, so nothing is rewritten.
    assert_eq!(
        row_state(&store, "turn:read-fail", &receipt.task_id),
        "settled",
        "读失败不许改行"
    );
    let after = store
        .task_children("turn:read-fail")
        .expect("rows")
        .into_iter()
        .find(|row| row.task_id == receipt.task_id)
        .expect("the child's row");
    assert_eq!(
        after.reserved_requests, reserved_before,
        "读失败不许动预算预留"
    );
    assert_eq!(
        store.task_results("turn:read-fail").expect("results").len(),
        1,
        "读失败不许再写一条结果"
    );

    // The record back: the same call answers with the child's real story, so `unknown` above was
    // the failed read talking, not the row's absence.
    let honest = restarted
        .resume_child(
            "turn:read-fail",
            &parent.parent_session_id,
            &receipt.task_id,
            "再补一段结论",
        )
        .await
        .expect_err("the live slot is still gone, so it still cannot be resumed");
    assert!(
        matches!(honest, TaskError::NotResumable { .. }),
        "记录回来之后要说真正的原因，而不是 unknown：{honest:?}"
    );
    assert!(
        restarted_gate.started().is_empty(),
        "被拒的 resume 一行都不许跑"
    );
}

/// The run number goes out of reach without touching the rest of the row.
///
/// `CHILD_COLUMNS` does not list `run_generation`, so every read that projects the row still
/// answers; only the read that asks *which run this is* fails. That split is the point: a resume
/// may not decide "there is no generation to check" from a record it never read (Astra).
fn hide_the_run_generation(root: &Path) {
    let database = root.join("store").join("harness.sqlite3");
    let connection = rusqlite::Connection::open(database).expect("open the store file");
    connection
        .execute_batch(
            "ALTER TABLE task_children RENAME COLUMN run_generation TO run_generation_hidden",
        )
        .expect("the run number is out of reach");
}

fn restore_the_run_generation(root: &Path) {
    let database = root.join("store").join("harness.sqlite3");
    let connection = rusqlite::Connection::open(database).expect("open the store file");
    connection
        .execute_batch(
            "ALTER TABLE task_children RENAME COLUMN run_generation_hidden TO run_generation",
        )
        .expect("the run number is back");
}

/// One shared goal: a resume that cannot read it must not run as if it had none.
fn corrupt_the_brief(root: &Path, task_id: &str) {
    let database = root.join("store").join("harness.sqlite3");
    let connection = rusqlite::Connection::open(database).expect("open the store file");
    connection
        .execute(
            "UPDATE task_children SET brief = ?1 WHERE task_id = ?2",
            rusqlite::params!["{\"goal\": not a brief", task_id],
        )
        .expect("the brief on record is unreadable");
}

fn clear_the_brief(root: &Path, task_id: &str) {
    let database = root.join("store").join("harness.sqlite3");
    let connection = rusqlite::Connection::open(database).expect("open the store file");
    connection
        .execute(
            "UPDATE task_children SET brief = NULL WHERE task_id = ?1",
            rusqlite::params![task_id],
        )
        .expect("the brief is gone");
}

/// The child the resume tests below start and settle, with the turn and gate it was started with.
async fn a_settled_child_for(
    root: &Path,
    store: &Store,
    turn: &str,
) -> (Arc<TaskService>, Arc<GateRunner>, ParentScope, String) {
    let (tasks, gate) = gated_service(root, store, 2);
    let parent = scope(turn, &workspace(root));
    let receipt = tasks
        .spawn(
            &parent,
            SpawnRequest {
                task: "写材料 A".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: TaskBudget::requests(2),
                deadline_ms: None,
                role_id: Some("executor".to_string()),
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("spawned");
    let task_id = receipt.task_id.clone();
    gate.release("写材料 A").await;
    wait_phase(&tasks, &task_id, ChildPhase::Settled).await;
    wait_row_state(store, turn, &task_id, "settled").await;
    (tasks, gate, parent, task_id)
}

/// A run number the record cannot answer is a **read failure**, never "no generation to check".
///
/// Astra (remaining): `durable_generation` folded every store error into `None`, and the resume
/// only refuses a row it can prove is `Some(0)` — so a record whose run number could not be read
/// came out as an admissible resume. The generation is the guard the settlement writes under;
/// deciding "there is nothing to check" from an unread record is the same guess this lane refuses
/// for a missing snapshot.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_run_number_the_record_cannot_answer_is_not_a_missing_generation() {
    let root = temp_root("resume-generation-read");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, gate, parent, task_id) =
        a_settled_child_for(&root, &store, "turn:generation-read").await;

    hide_the_run_generation(&root);
    let error = tasks
        .resume_child(
            "turn:generation-read",
            &parent.parent_session_id,
            &task_id,
            "第二轮",
        )
        .await
        .expect_err("a run number nobody could read must not be resumed as if there were none");
    restore_the_run_generation(&root);

    assert!(
        matches!(error, TaskError::StoreRead { .. }),
        "读失败必须原样报成 store 失败：{error:?}"
    );
    assert!(
        !matches!(error, TaskError::UnknownTask(_)),
        "读失败不许折叠成\"没有这个任务\"：{error:?}"
    );
    assert!(
        !matches!(error, TaskError::NotResumable { .. }),
        "读失败不是对这个孩子的判断，不许报成\"续不上\"：{error:?}"
    );
    assert!(
        error.to_string().contains("could not be read"),
        "话要说清是记录读不到：{error}"
    );
    assert_eq!(
        gate.started(),
        vec!["写材料 A"],
        "读失败不许启动任何一胎：{:?}",
        gate.started()
    );
    assert_eq!(
        row_state(&store, "turn:generation-read", &task_id),
        "settled",
        "读失败不许改行"
    );
    assert_eq!(
        store.task_generation(&task_id).expect("generation"),
        Some(1),
        "行还是那一代，没人动过它"
    );

    // The record back: the very same call is admitted, so the refusal above was the failed read
    // talking, not the child's real story.
    tasks
        .resume_child(
            "turn:generation-read",
            &parent.parent_session_id,
            &task_id,
            "第二轮",
        )
        .await
        .expect("with its run number back the child resumes");
    wait_contexts(&gate, 2).await;
    gate.release("第二轮").await;
}

/// A brief the row **holds but cannot decode** is not a child that had no brief.
///
/// The same folding, one read further in: `durable_brief` mapped a decode failure to `None`, and
/// `None` means "this child was started on its own instruction". A batch child resumed without
/// its shared goal is a different job than the one it was accepted under — decided from a record
/// nobody could read. The read failure travels as the store's failure instead.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_brief_the_record_holds_but_cannot_decode_is_not_a_child_without_one() {
    let root = temp_root("resume-brief-read");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, gate, parent, task_id) =
        a_settled_child_for(&root, &store, "turn:brief-read").await;

    corrupt_the_brief(&root, &task_id);
    let error = tasks
        .resume_child(
            "turn:brief-read",
            &parent.parent_session_id,
            &task_id,
            "第二轮",
        )
        .await
        .expect_err("a shared goal nobody can read must not be resumed as no goal at all");
    clear_the_brief(&root, &task_id);

    assert!(
        matches!(error, TaskError::StoreRead { .. }),
        "brief 读不出来也是 store 读失败：{error:?}"
    );
    assert!(
        !matches!(error, TaskError::UnknownTask(_)),
        "读失败不许折叠成\"没有这个任务\"：{error:?}"
    );
    assert!(
        !matches!(error, TaskError::NotResumable { .. }),
        "读失败不是对这个孩子的判断：{error:?}"
    );
    let spoken = error.to_string();
    assert!(
        spoken.contains("could not be read") && spoken.contains("brief"),
        "话要点名是那份 brief 读不到：{spoken}"
    );
    assert_eq!(
        gate.started(),
        vec!["写材料 A"],
        "读失败不许启动任何一胎：{:?}",
        gate.started()
    );
    assert_eq!(
        row_state(&store, "turn:brief-read", &task_id),
        "settled",
        "读失败不许改行"
    );

    // With a readable record (no brief at all this time) the same call resumes: the refusal was
    // the unreadable brief, not the child.
    tasks
        .resume_child(
            "turn:brief-read",
            &parent.parent_session_id,
            &task_id,
            "第二轮",
        )
        .await
        .expect("a row without a brief resumes as a single job");
    wait_contexts(&gate, 2).await;
    gate.release("第二轮").await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_renamed_role_or_a_changed_model_does_not_change_what_a_resume_runs() {
    let root = temp_root("resume-snapshot");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, gate) = gated_service(&root, &store, 2);
    let parent = scope("turn:resume", &workspace(&root));
    let receipt = tasks
        .spawn(
            &parent,
            SpawnRequest {
                task: "写材料 A".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: TaskBudget::requests(2),
                deadline_ms: None,
                role_id: Some("executor".to_string()),
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("spawned");
    let task_id = receipt.task_id.clone();
    gate.release("写材料 A").await;
    wait_phase(&tasks, &task_id, ChildPhase::Settled).await;
    let before = gate_contexts(&gate).remove(0);

    // 配置变了：主模型换到另一条连接
    let mut document = connections_document(three_roles());
    document["assistantModelRef"] = json!({"connectionId": "conn:work", "modelId": "review-model"});
    seed_connections(&store, document);

    tasks
        .resume_child(
            "turn:resume",
            &parent.parent_session_id,
            &task_id,
            "再补一段",
        )
        .await
        .expect("accepted");
    let contexts = wait_contexts(&gate, 2).await;
    let second = contexts.last().expect("resumed");
    assert_eq!(
        second.child_session_id, before.child_session_id,
        "换配置不换会话"
    );
    // 真正的判据：这一胎记的还是最初那一个模型，不是刚换上的 review-model
    let tree = tasks.tree("turn:resume");
    let child = tree["children"]
        .as_array()
        .and_then(|children| children.first())
        .cloned()
        .expect("a child row");
    assert_eq!(
        child["role"]["modelRef"]["modelId"],
        json!("main-model"),
        "resume 用了今天目录里的新模型：{child}"
    );
    assert_eq!(child["role"]["name"], json!("Planner"), "{child}");
}

// ---------------------------------------------------------------------------
// ⑨ F3 Task 2 复审：durable 状态必须跟着内存走（queued 也是合法起点）
// ---------------------------------------------------------------------------

/// The row's `state` for one child, read from the store (the durable story, not the projection).
fn row_state(store: &Store, parent_turn_id: &str, task_id: &str) -> String {
    store
        .task_children(parent_turn_id)
        .expect("rows")
        .into_iter()
        .find(|row| row.task_id == task_id)
        .unwrap_or_else(|| panic!("no row for {task_id}"))
        .state
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_queued_row_is_moved_on_durably_by_admission_and_by_a_cancel() {
    let root = temp_root("queue-durable");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (items, tasks, gate) = batch_of_four(&root, &store, 2).await;
    let admitted = items[2].task_id.clone().unwrap();
    let cancelled = items[3].task_id.clone().unwrap();

    // ① 排队时：durable 就是 queued，且没有预留
    assert_eq!(row_state(&store, "turn:queue", &admitted), "queued");
    assert_eq!(row_state(&store, "turn:queue", &cancelled), "queued");

    // ② 停一个还在排队的：durable 必须从 queued 走到 settled（改前 set_state 只认
    //    spawned/running，这一步会静默失败、行永远停在 queued）
    let parent = scope("turn:queue", &workspace(&root));
    tasks
        .cancel_child(
            "turn:queue",
            &parent.parent_session_id,
            &cancelled,
            "user stop",
        )
        .await
        .expect("cancelling a queued child is accepted");
    wait_phase(&tasks, &cancelled, ChildPhase::Settled).await;
    assert_eq!(
        row_state(&store, "turn:queue", &cancelled),
        "settled",
        "排队中被停的孩子，行必须跟着走到 settled"
    );

    // ③ 补位时：durable 必须从 queued 走到 running
    gate.release("写材料 A").await;
    wait_phase(&tasks, &admitted, ChildPhase::Running).await;
    assert_eq!(
        row_state(&store, "turn:queue", &admitted),
        "running",
        "被补位放行的孩子，行必须跟着走到 running"
    );

    gate.release("写材料 B").await;
    gate.release("写材料 C").await;
}

// ---------------------------------------------------------------------------
// ⑩ F3 Task 2 复审：resume 的执行目标来自**快照**，不是今天的目录
// ---------------------------------------------------------------------------

fn last_pin_facts(gate: &Arc<GateRunner>) -> ChildSpawnFacts {
    gate.facts
        .lock()
        .expect("facts")
        .last()
        .cloned()
        .expect("pin was called at least once")
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_resume_pins_the_frozen_target_even_after_the_directory_moves() {
    let root = temp_root("resume-frozen");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, gate) = gated_service(&root, &store, 2);
    let parent = scope("turn:frozen", &workspace(&root));
    let receipt = tasks
        .spawn(
            &parent,
            SpawnRequest {
                task: "写材料 A".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: TaskBudget::requests(2),
                deadline_ms: None,
                role_id: Some("executor".to_string()),
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("spawned");
    let task_id = receipt.task_id.clone();
    // 第一胎 pin 的时候**没有**快照：它是"现在这只"的构造
    assert!(
        last_pin_facts(&gate).snapshot.is_none(),
        "首次 spawn 不该带快照"
    );
    gate.release("写材料 A").await;
    wait_phase(&tasks, &task_id, ChildPhase::Settled).await;

    // 目录搬家：模型换人、facts 改小、协议与端点都换掉
    let mut document = connections_document(three_roles());
    document["assistantModelRef"] = json!({"connectionId": "conn:work", "modelId": "review-model"});
    document["connections"][1]["models"][0]["facts"] = json!({
        "contextWindow": {"value": 999, "source": "user"},
        "maxOutputTokens": {"value": 111, "source": "user"},
        "toolCalling": {"state": "supported", "source": "user"},
    });
    document["connections"][1]["baseUrl"] = json!("http://127.0.0.1:65000/moved");
    document["connections"][1]["protocol"] = json!("openai_chat");
    seed_connections(&store, document);

    tasks
        .resume_child(
            "turn:frozen",
            &parent.parent_session_id,
            &task_id,
            "再补一段",
        )
        .await
        .expect("accepted");
    let facts = last_pin_facts(&gate);
    let snapshot = facts
        .snapshot
        .clone()
        .expect("resume must pin from the snapshot");
    // 执行的还是**原来那只**：模型、端点、窗口、facts 逐字是 spawn 时那一份
    assert_eq!(snapshot.model_id, "work-model", "{snapshot:?}");
    assert_eq!(
        snapshot.base_url.as_deref(),
        Some("http://127.0.0.1:9/v1"),
        "端点必须来自快照，不是刚搬到 65000 的那个：{snapshot:?}"
    );
    assert_eq!(
        snapshot.protocol.as_deref(),
        Some("anthropic_messages"),
        "协议必须来自快照：{snapshot:?}"
    );
    assert_eq!(snapshot.context_window, Some(32768), "{snapshot:?}");
    assert_eq!(snapshot.max_output_tokens, Some(4096), "{snapshot:?}");
    assert_eq!(
        snapshot.facts["contextWindow"]["value"],
        json!(32768),
        "facts 也必须是 spawn 时那份：{snapshot:?}"
    );
    // 快照里没有任何密钥字段
    let text = serde_json::to_string(&snapshot).expect("json");
    assert!(!text.contains("sk-"), "{text}");
    assert!(!text.contains("provider/work"), "{text}");
    // 认证方式：这条连接没写 `authMode`（= `bearer`），快照因此**不写**这一格——落盘的行与
    // 这一格存在之前逐字相同（`provider_factory::frozen_auth_mode` 的读则的另一半）。
    assert_eq!(snapshot.auth_mode, None, "{snapshot:?}");
    assert!(
        !text.contains("authMode"),
        "a bearer child's frozen row must not add the field: {text}"
    );
    gate.release("再补一段").await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_child_without_a_role_also_resumes_on_its_frozen_target() {
    let root = temp_root("resume-frozen-norole");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, gate) = gated_service(&root, &store, 2);
    let parent = scope("turn:frozen-norole", &workspace(&root));
    let receipt = tasks
        .spawn(
            &parent,
            SpawnRequest {
                task: "读一遍这个文件".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: TaskBudget::requests(2),
                deadline_ms: None,
                role_id: None,
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("spawned");
    let task_id = receipt.task_id.clone();
    gate.release("读一遍这个文件").await;
    wait_phase(&tasks, &task_id, ChildPhase::Settled).await;

    // 父模型与那条连接的 facts 都改了
    let mut document = connections_document(three_roles());
    document["assistantModelRef"] = json!({"connectionId": "conn:main", "modelId": "main-model"});
    document["connections"][1]["models"][0]["facts"] = json!({
        "contextWindow": {"value": 999, "source": "user"},
        "maxOutputTokens": {"value": 111, "source": "user"},
    });
    seed_connections(&store, document);

    tasks
        .resume_child(
            "turn:frozen-norole",
            &parent.parent_session_id,
            &task_id,
            "接着读",
        )
        .await
        .expect("accepted");
    let facts = last_pin_facts(&gate);
    let snapshot = facts
        .snapshot
        .clone()
        .expect("no-role resume pins from its snapshot too");
    assert_eq!(snapshot.model_id, "work-model", "{snapshot:?}");
    assert_eq!(snapshot.context_window, Some(32768), "{snapshot:?}");
    assert_eq!(
        snapshot.facts["contextWindow"]["value"],
        json!(32768),
        "父模型的改动不许替换这只孩子的执行目标：{snapshot:?}"
    );
    gate.release("接着读").await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_row_without_an_execution_snapshot_is_refused_not_rebuilt() {
    let root = temp_root("resume-no-snapshot");
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, gate) = gated_service(&root, &store, 2);
    let parent = scope("turn:old-row", &workspace(&root));
    // 上一版写下的一行：settled，但没有 exec_snapshot
    store
        .task_record_spawn(pet_store::TaskChildRow {
            task_id: "task:old-0001".to_string(),
            parent_turn_id: "turn:old-row".to_string(),
            parent_session_id: parent.parent_session_id.clone(),
            child_session_id: "session:parent::old".to_string(),
            workspace_mode: "read_only".to_string(),
            allowed_paths: Vec::new(),
            reserved_requests: 2,
            state: "settled".to_string(),
            created_at: "2026-11-22T00:00:00.000Z".to_string(),
            updated_at: "2026-11-22T00:00:00.000Z".to_string(),
            role_id: Some("executor".to_string()),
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
            wall_clock_ms: None,
            tool_time_ms: None,
            detached: false,
            origin: None,
        })
        .expect("row");

    let error = tasks
        .resume_child(
            "turn:old-row",
            &parent.parent_session_id,
            "task:old-0001",
            "继续",
        )
        .await
        .expect_err("a row with no execution snapshot cannot be resumed");
    let text = error.to_string();
    assert!(text.contains("snapshot"), "{text}");
    assert!(gate.started().is_empty(), "拒绝的 resume 一行都不许跑");
}

// ---------------------------------------------------------------------------
// the directory is a store read too
// ---------------------------------------------------------------------------

/// Moves the committed role directory out of the store's reach: the **read** fails while every
/// role is still on disk. Same trigger as `break_the_task_table`, different table — the fish
/// school document is read through `Store::config_get`.
fn break_the_directory(root: &Path) {
    let database = root.join("store").join("harness.sqlite3");
    let connection = rusqlite::Connection::open(database).expect("open the store file");
    connection
        .execute_batch("ALTER TABLE config_documents RENAME TO config_documents_unreachable")
        .expect("the directory is moved out of reach");
}

fn restore_the_directory(root: &Path) {
    let database = root.join("store").join("harness.sqlite3");
    let connection = rusqlite::Connection::open(database).expect("open the store file");
    connection
        .execute_batch("ALTER TABLE config_documents_unreachable RENAME TO config_documents")
        .expect("the directory is restored");
}

/// A batch whose directory cannot be read is **refused as a whole**, and the reason says the
/// store could not be read — not "the school is off", which is what an empty document says.
///
/// `preflight_batch` read the directory through `.ok().flatten()`, so a storage fault arrived as
/// `Value::Null`: every role looked unconfigured and the refusal blamed the user's setting. The
/// refusal is still before any side effect (no task id, no row, no event, no runner, no
/// reservation), and with the directory back the very same batch starts both items — the roles
/// were there the whole time, and the pool was never touched.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn an_unreadable_directory_refuses_the_whole_batch_before_anything_is_created() {
    let root = temp_root("directory-read-fail");
    let ws = workspace(&root);
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    // The pool holds exactly what two items need (16 + 16 of 32): a refused batch that had
    // reserved anything would leave the repaired one unaffordable.
    let (tasks, seen, runs) = service_with(&root, &store, 4, false);
    let parent = scope("turn:directory-read-fail", &ws);
    let batch = || {
        let mut first = item("executor", "写材料 A");
        first.request.budget = TaskBudget::requests(16);
        let mut second = item("reviewer", "写材料 B");
        second.request.budget = TaskBudget::requests(16);
        BatchRequest {
            shared: shared(),
            items: vec![first, second],
        }
    };

    break_the_directory(&root);
    let outcome = tasks.spawn_batch(&parent, batch()).await;
    restore_the_directory(&root);

    let refusal = outcome
        .refusal
        .clone()
        .expect("目录读不到要整批拒，不许当成\"没配角色\"继续跑");
    assert!(
        refusal.contains("could not be read"),
        "拒绝要说清是读不到：{refusal}"
    );
    assert!(
        refusal.contains("storage_io_error"),
        "拒绝要带上 store 自己的码，而不是只给一句话：{refusal}"
    );
    assert!(
        !refusal.contains("fish school is off") && !refusal.contains("no such role"),
        "读失败不许说成鱼群没开或角色没配：{refusal}"
    );
    assert!(
        outcome.items.is_empty(),
        "整批拒时一项都不许回执：{outcome:?}"
    );

    // 零 child / 零事件 / 零 runner：拒绝发生在任何副作用之前。
    assert!(
        tasks.list("turn:directory-read-fail").is_empty(),
        "被拒的批量留下了 child：{:?}",
        tasks.list("turn:directory-read-fail")
    );
    assert!(
        tasks.events("turn:directory-read-fail").is_empty(),
        "被拒的批量留下了事件：{:?}",
        tasks.events("turn:directory-read-fail")
    );
    assert_eq!(runs.load(Ordering::SeqCst), 0, "被拒的批量不许跑 runner");
    assert!(seen.lock().expect("seen").is_empty());

    // 目录一直在，预算池也没被动过：修好之后同一批照样整批起得来。
    let repaired = tasks.spawn_batch(&parent, batch()).await;
    assert!(
        repaired.refusal.is_none(),
        "目录修好后不该再被拒：{repaired:?}"
    );
    assert_eq!(repaired.started(), 2, "两件都该起：{repaired:?}");
    for entry in &repaired.items {
        assert!(
            entry.task_id.is_some(),
            "每件都要有自己的 task id：{entry:?}"
        );
        assert!(entry.error.is_none(), "修好后不许再有错：{entry:?}");
    }
    assert_eq!(
        store
            .task_children("turn:directory-read-fail")
            .expect("rows read")
            .len(),
        2,
        "只有修好之后那一批落行"
    );
}

// ---------------------------------------------------------------------------
// ⑪ 全自动批量：不传 roleId、自动角色/模型、预检拒绝、模型可见 schema
// ---------------------------------------------------------------------------

fn auto_item(task: &str, mode: WorkspaceMode) -> BatchItemRequest {
    BatchItemRequest {
        request: SpawnRequest {
            task: task.to_string(),
            workspace_mode: mode,
            allowed_paths: Vec::new(),
            budget: TaskBudget::requests(2),
            deadline_ms: None,
            role_id: None,
            detach: false,
            origin: Default::default(),
        },
        brief: ChildBrief::default(),
    }
}

#[test]
fn a_batch_without_role_ids_parses_and_leaves_the_role_to_the_service() {
    let root = temp_root("no-role-parse");
    let ctx = tool_context(&root);
    let arguments = json!({
        "shared": {"goal": "整理两份材料"},
        "tasks": [
            {"task": "读资料 A"},
            {"task": "改文件 B", "workspaceMode": "isolated_write"}
        ],
    });
    let SpawnShape::Batch(batch) = spawn_shape(&arguments, &ctx).expect("a roleless batch parses")
    else {
        panic!("tasks means batch");
    };
    assert_eq!(batch.items.len(), 2);
    assert_eq!(batch.items[0].call.role_id, None);
    assert_eq!(batch.items[1].call.role_id, None);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_service_assigns_auto_roles_and_model_snapshots_to_a_roleless_batch() {
    let root = temp_root("no-role-auto");
    let ws = workspace(&root);
    let store = open_store(&root);
    seed_connections(&store, connections_document(json!([])));
    let (tasks, seen, _runs) = service(&root, &store, 4);
    let parent = scope("turn:auto-batch", &ws);

    let outcome = tasks
        .spawn_batch(
            &parent,
            BatchRequest {
                shared: shared(),
                items: vec![
                    auto_item("整理资料并给出计划", WorkspaceMode::ReadOnly),
                    auto_item("实现这个小改动", WorkspaceMode::IsolatedWrite),
                    auto_item("审查实现并找反例", WorkspaceMode::ReadOnly),
                ],
            },
        )
        .await;
    assert!(outcome.refusal.is_none(), "{outcome:?}");
    assert_eq!(outcome.items.len(), 3);
    let roles: Vec<&str> = outcome
        .items
        .iter()
        .map(|item| item.role_id.as_str())
        .collect();
    assert_eq!(
        roles,
        vec!["planner", "executor", "reviewer"],
        "{outcome:?}"
    );

    let rows = wait_rows(&store, "turn:auto-batch", 3).await;
    for row in &rows {
        assert_eq!(
            row.role_model_connection_id.as_deref(),
            Some("conn:main"),
            "{}",
            row.role_id.as_deref().unwrap_or("missing role")
        );
        assert_eq!(row.role_model_id.as_deref(), Some("main-model"));
        assert!(row.role_id.is_some(), "role id must be recorded: {row:?}");
        let snapshot: Value = serde_json::from_str(
            row.exec_snapshot
                .as_deref()
                .expect("the row carries its execution snapshot"),
        )
        .expect("snapshot is JSON");
        let reason = snapshot["selectionReason"]
            .as_str()
            .expect("the snapshot records why the model was selected");
        assert!(reason.contains("assistantModelRef"), "{reason}");
    }
    // The child's own system section carries the Harness-generated role duty.
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
    while seen.lock().expect("seen").len() < 3 {
        assert!(std::time::Instant::now() < deadline, "children never ran");
        tokio::time::sleep(std::time::Duration::from_millis(5)).await;
    }
    let contexts = seen.lock().expect("seen").clone();
    let executor = contexts
        .iter()
        .find(|ctx| ctx.role_id.as_deref() == Some("executor"))
        .expect("executor child");
    let section = child_system_section(executor);
    assert!(section.contains("Executor role (executor)"), "{section}");
    assert!(section.contains("isolated copy"), "{section}");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn service_preflight_refuses_overlapping_isolated_write_batch_before_side_effects() {
    let root = temp_root("service-write-conflict");
    let ws = workspace(&root);
    let store = open_store(&root);
    seed_connections(&store, connections_document(three_roles()));
    let (tasks, seen, runs) = service(&root, &store, 4);
    let parent = scope("turn:write-conflict", &ws);
    let mut first = item("executor", "改 A");
    first.request.allowed_paths = vec!["src/a.rs".to_string()];
    let mut second = item("executor", "也改 A");
    second.request.allowed_paths = vec!["src".to_string()];
    let outcome = tasks
        .spawn_batch(
            &parent,
            BatchRequest {
                shared: shared(),
                items: vec![first, second],
            },
        )
        .await;
    let refusal = outcome
        .refusal
        .as_deref()
        .expect("the service preflight shares the tool's write-overlap rule");
    assert!(
        refusal.contains("tasks[0]") && refusal.contains("tasks[1]") && refusal.contains("src"),
        "{refusal}"
    );
    assert!(outcome.items.is_empty(), "a refused batch starts nothing");
    assert!(
        store
            .task_children("turn:write-conflict")
            .expect("read rows")
            .is_empty(),
        "no durable row exists before preflight passes"
    );
    assert!(
        runs.load(Ordering::SeqCst) == 0,
        "no child runner was invoked"
    );
    assert!(seen.lock().expect("seen").is_empty());
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn preflight_refuses_a_batch_when_no_model_is_buildable_and_leaves_no_side_effect() {
    let root = temp_root("model-preflight");
    let ws = workspace(&root);
    let store = open_store(&root);
    // Two tests in one: a model without a window, and a connection whose key is never set.
    for (label, document, expected) in [
        (
            "no-window",
            json!({
                "connections": [{
                    "connectionId": "conn:main",
                    "protocol": "openai_chat",
                    "baseUrl": "https://main.example.invalid/v1",
                    "models": [{"id": "main-model", "facts": {}}]
                }],
                "assistantModelRef": {"connectionId": "conn:main", "modelId": "main-model"},
                "sessionModelRefs": {},
                "fishSchool": {"enabled": true}
            }),
            "context window",
        ),
        (
            "no-key",
            json!({
                "connections": [{
                    "connectionId": "conn:unkeyed",
                    "protocol": "openai_chat",
                    "baseUrl": "https://unkeyed.example.invalid/v1",
                    "models": [{"id": "unkeyed-model", "facts": {
                        "contextWindow": {"value": 32768, "source": "user"},
                        "maxOutputTokens": {"value": 4096, "source": "user"},
                        "toolCalling": {"state": "supported", "source": "user"}
                    }}]
                }],
                "assistantModelRef": {"connectionId": "conn:unkeyed", "modelId": "unkeyed-model"},
                "sessionModelRefs": {},
                "fishSchool": {"enabled": true}
            }),
            "unkeyed",
        ),
        (
            "unknown-tool-calling",
            json!({
                "connections": [{
                    "connectionId": "conn:main",
                    "protocol": "openai_chat",
                    "baseUrl": "https://main.example.invalid/v1",
                    "models": [{"id": "main-model", "facts": {
                        "contextWindow": {"value": 32768, "source": "user"},
                        "maxOutputTokens": {"value": 4096, "source": "user"},
                        "toolCalling": {"state": "unknown", "source": "absent"}
                    }}]
                }],
                "assistantModelRef": {"connectionId": "conn:main", "modelId": "main-model"},
                "sessionModelRefs": {},
                "fishSchool": {"enabled": true}
            }),
            "tool calling unknown",
        ),
    ] {
        seed_connections(&store, document);
        let (tasks, seen, runs) = service(&root, &store, 4);
        let parent = scope(&format!("turn:{label}"), &ws);
        let outcome = tasks
            .spawn_batch(
                &parent,
                BatchRequest {
                    shared: shared(),
                    items: vec![
                        auto_item("整理资料", WorkspaceMode::ReadOnly),
                        auto_item("实现改动", WorkspaceMode::IsolatedWrite),
                    ],
                },
            )
            .await;
        let refusal = outcome
            .refusal
            .clone()
            .unwrap_or_else(|| panic!("{label}: an unusable model must refuse the whole batch"));
        assert!(
            refusal.contains(expected) || refusal.contains("credential"),
            "{label}: refusal names the reason: {refusal}"
        );
        assert!(outcome.items.is_empty(), "{label}: {outcome:?}");
        assert!(store
            .task_children(&format!("turn:{label}"))
            .expect("rows")
            .is_empty());
        assert!(tasks.list(&format!("turn:{label}")).is_empty());
        assert!(tasks.events(&format!("turn:{label}")).is_empty());
        assert_eq!(
            runs.load(Ordering::SeqCst),
            0,
            "{label}: runner never called"
        );
        assert!(seen.lock().expect("seen").is_empty());
    }
}

#[test]
fn the_spawn_schema_drops_role_id_only_while_the_school_is_on() {
    let root = temp_root("schema-auto");
    let ws = workspace(&root);
    let store = open_store(&root);
    seed_connections(&store, connections_document(json!([])));
    let (tasks, _seen, _runs) = service(&root, &store, 4);
    let tool = spawn_tool(&tasks);
    let descriptor = Tool::descriptor(&tool);
    let items = &descriptor.parameters["properties"]["tasks"]["items"];
    assert_eq!(items["required"], json!(["task"]), "{descriptor:?}");
    assert!(
        items["properties"].get("roleId").is_none(),
        "the auto contract does not ask the model for roleId: {descriptor:?}"
    );

    // Fish school off: the legacy schema is byte-for-byte the old one.
    let mut off = connections_document(json!([]));
    off["fishSchool"] = json!({"enabled": false});
    seed_connections(&store, off);
    let service_off = TaskService::new(
        TaskConfig::new(4),
        Arc::new(Settle {
            runs: Arc::new(AtomicUsize::new(0)),
            seen: Arc::new(Mutex::new(Vec::new())),
            hold: false,
        }),
        root.join("tasks-off"),
    )
    .with_store(store.clone());
    let tool_off = spawn_tool(&service_off);
    let legacy = Tool::descriptor(&tool_off);
    let legacy_items = &legacy.parameters["properties"]["tasks"]["items"];
    assert_eq!(
        legacy_items["required"],
        json!(["roleId", "task"]),
        "{legacy:?}"
    );
    assert!(legacy_items["properties"].get("roleId").is_some());
    let _ = ws;
}
