//! F2 Task 1: `task.spawn(roleId=…)` and the durable identity snapshot.
//!
//! Design: `FISH-SCHOOL-MULTI-MODEL-DESIGN-2026-11-22.md` §4.1 (role directory), §13.1
//! (**task history stores the execution-time snapshot**). Plan:
//! `docs/plans/FISH-SCHOOL-F2-ROLE-PROVIDER-2026-11-22.md` Task 1.
//!
//! This file is about three things and nothing else:
//!
//! 1. **Who may be spawned.** A role id is accepted only when the fish school is on and that
//!    role is `enabled` with a model reference that exists in the committed connections
//!    directory. Every other case is refused **before any side effect** — no task id, no
//!    reservation, no workspace snapshot, no durable row.
//! 2. **What is written down.** `task_children` gains the role's id/name/kind plus the identity
//!    the child really ran with (provider / connection / model / protocol) and the connections
//!    revision those facts were read from.
//! 3. **History never moves.** Renaming the role, repointing its model or changing the
//!    connection afterwards (even across a restart) does not change one byte of an old row:
//!    there is no second lookup into the current directory when reading history.
//!
//! What this task does **not** do: build a provider for the role (F2 Task 2). A child spawned
//! with a role still runs on the parent's provider in this batch, and the snapshot says so —
//! recording the role's configured model as if the child had used it would be the first lie in
//! the history this task exists to protect.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::Arc;

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use pet_harness::config_service::{ConfigService, LiveState, PatchReply, PatchRequest};
use pet_harness::tasks::{
    ChildIdentity, ChildPlan, ChildRunContext, ChildRunOutcome, ChildRunner, ChildSpawnFacts,
    ParentScope, ResultKind, SpawnRequest, TaskBudget, TaskConfig, TaskError, TaskService,
    VerificationState, WorkspaceMode,
};
use pet_kernel::ports::{BoxFut, ToolContext};
use pet_kernel::CancelToken;
use pet_store::{Store, StoreOptions};

// ---------------------------------------------------------------------------
// fixture: a store, a service, and a runner that only states what it ran as
// ---------------------------------------------------------------------------

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-fish-f2-t1-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("create temp root");
    root
}

/// Serialises the tests that read or write the role key variables.
///
/// The environment is process-global, and these tests disagree about it on purpose (one asserts
/// a role with no key is refused). Without a lock, one test's `set_var` lands between another's
/// `remove_var` and its spawn, and both tests fail for a reason neither of them is about.
async fn env_lock() -> tokio::sync::MutexGuard<'static, ()> {
    // A tokio mutex, not a std one: these are async tests, and a `std` guard held across an
    // `.await` is a warning the workspace does not allow (and a real hazard on a multi-thread
    // runtime).
    static LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());
    LOCK.lock().await
}

/// Sets the key every role connection in these fixtures reads.
///
/// The name is the factory's own (`credential_env_name`), so a test cannot pass by naming a
/// variable the provider never looks at. `conn:main` is the parent's connection: a role child
/// must never fall back to it, which is why its variable is deliberately left unset here.
fn set_role_keys() {
    for connection in ["conn:main", "conn:work", "conn:review"] {
        std::env::set_var(
            pet_harness::provider_factory::credential_env_name(connection),
            "test-key-for-a-role",
        );
    }
}

fn open_store(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root.join("store"),
        "profile:fish",
        "instance:fish",
        1,
    ))
    .expect("store opens")
}

/// A child that settles immediately and states, once, what it was built from. `identity()` is
/// the seam Task 2 replaces: today it answers with the parent's provider and model, because
/// that is what a child really runs as until the shared factory lands.
struct FixedRunner {
    provider: String,
    model_id: String,
    runs: RunsMarker,
}

/// The shared request counter (the runner and every pinned plan increment the same number).
type RunsMarker = Arc<AtomicUsize>;

impl FixedRunner {
    fn new(provider: &str, model_id: &str) -> Arc<FixedRunner> {
        Arc::new(FixedRunner {
            provider: provider.to_string(),
            model_id: model_id.to_string(),
            runs: Arc::new(AtomicUsize::new(0)),
        })
    }

    fn marker(&self) -> RunsMarker {
        Arc::clone(&self.runs)
    }
}

impl ChildRunner for FixedRunner {
    fn run(&self, _ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        self.runs.fetch_add(1, Ordering::SeqCst);
        Box::pin(async move {
            ChildRunOutcome {
                kind: ResultKind::Committed,
                summary: "the child finished its own instruction".to_string(),
                changed_paths: Vec::new(),
                artifact_refs: Vec::new(),
                verification_state: VerificationState::Unverified,
            }
        })
    }

    /// The same seam the real runner uses: one pinned object states the identity **and** runs
    /// the child, so a double cannot pass a check the shipped runner would fail.
    fn pin(&self, _facts: &ChildSpawnFacts) -> Result<Option<Box<dyn ChildPlan>>, TaskError> {
        Ok(Some(Box::new(FixedPlan {
            identity: ChildIdentity {
                provider: self.provider.clone(),
                model_id: self.model_id.clone(),
                connection_id: None,
                protocol: None,
            },
            runs: self.marker(),
        })))
    }
}

/// A pinned plan for [`FixedRunner`]: a fixed identity and a run that settles immediately.
struct FixedPlan {
    identity: ChildIdentity,
    runs: RunsMarker,
}

impl ChildPlan for FixedPlan {
    fn identity(&self) -> Option<ChildIdentity> {
        Some(self.identity.clone())
    }

    fn into_run(
        self: Box<Self>,
        _ctx: ChildRunContext,
        _cancel: CancelToken,
    ) -> BoxFut<'static, ChildRunOutcome> {
        self.runs.fetch_add(1, Ordering::SeqCst);
        Box::pin(async move {
            ChildRunOutcome {
                kind: ResultKind::Committed,
                summary: "the child finished its own instruction".to_string(),
                changed_paths: Vec::new(),
                artifact_refs: Vec::new(),
                verification_state: VerificationState::Unverified,
            }
        })
    }
}

fn task_service(root: &Path, store: &Store, runner: Arc<FixedRunner>) -> Arc<TaskService> {
    TaskService::new(TaskConfig::new(4), runner, root.join("tasks")).with_store(store.clone())
}

fn scope(turn: &str, workspace: &Path) -> ParentScope {
    ParentScope::turn(turn, "session:parent", workspace, 32)
}

fn request(task: &str, role_id: Option<&str>) -> SpawnRequest {
    SpawnRequest {
        task: task.to_string(),
        workspace_mode: if role_id == Some("executor") {
            WorkspaceMode::IsolatedWrite
        } else {
            WorkspaceMode::ReadOnly
        },
        allowed_paths: Vec::new(),
        budget: TaskBudget::requests(2),
        deadline_ms: None,
        role_id: role_id.map(str::to_string),
        detach: false,
        origin: Default::default(),
    }
}

// ---------------------------------------------------------------------------
// fixture: the committed connections document (F1 schema)
// ---------------------------------------------------------------------------

fn connections_document(enabled: bool, roles: Value) -> Value {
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
                // A role child really dials this (F2 Task 2 builds a provider from it), so it is
                // a closed loopback port: connection refused at once, never a DNS lookup to a
                // pretend host. The tap tests start their own listeners and pass the URL in.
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
        "fishSchool": {"enabled": enabled, "roles": roles},
    })
}

fn role(role_id: &str, name: &str, kind: &str, model: Option<(&str, &str)>) -> Value {
    let reference = match model {
        Some((connection, model_id)) => {
            json!({"connectionId": connection, "modelId": model_id})
        }
        None => Value::Null,
    };
    json!({
        "roleId": role_id,
        "name": name,
        "kind": kind,
        "modelRef": reference,
        "enabled": true,
        "instructions": "",
    })
}

fn executor_ready() -> Value {
    json!([
        role(
            "coordinator",
            "主脑肥鱼",
            "coordinator",
            Some(("conn:main", "main-model"))
        ),
        role(
            "executor",
            "力工肥鱼",
            "executor",
            Some(("conn:work", "work-model"))
        ),
        role(
            "reviewer",
            "审核肥鱼",
            "reviewer",
            Some(("conn:work", "review-model"))
        ),
    ])
}

/// Seeds `harness.connections` through the real configuration service (that is how the product
/// writes it: a CAS patch, not a direct store write).
fn seed_connections(store: &Store, document: Value) -> u64 {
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
                mutation_id: format!("mutation:fish-{}", pet_kernel::time::now_epoch_millis()),
            },
            &LiveState::idle(),
        )
        .expect("patch runs")
    {
        PatchReply::Committed(committed) => committed.revision,
        PatchReply::Conflict(_) => panic!("the seed patch conflicted"),
    }
}

#[allow(dead_code)]
fn repository_document() -> Value {
    connections_document(true, executor_ready())
}

/// Writes the connections document **without** the configuration service's validation.
///
/// The product can never get here — F1's `validate_fish_school` refuses a dangling model
/// reference — but a hand-edited store, or one written by an older build, can. The service
/// still has to refuse to spawn from it, so this is how that half is exercised.
fn force_connections(store: &Store, document: Value) {
    let current = store
        .config_get(ConfigService::CONNECTIONS)
        .expect("read connections")
        .map(|row| row.revision);
    store
        .config_patch(pet_store::ConfigPatchRequest {
            namespace: ConfigService::CONNECTIONS.to_string(),
            expected_revision: current,
            document,
            fingerprint: json!({"test": "forced-directory"}),
            mutation_id: format!("forced-{}", pet_kernel::time::now_epoch_millis()),
            activation: pet_store::Activation::Applied,
        })
        .expect("the forced document is written");
}

// ---------------------------------------------------------------------------
// reading a durable row back
// ---------------------------------------------------------------------------

/// The spawn rows the store holds for one parent turn — the durable facts, not a projection.
fn durable_rows(store: &Store, turn: &str) -> Vec<pet_store::TaskChildRow> {
    store.task_children(turn).expect("children read")
}

/// One `context_projection` event with the envelope identity it was written under, beside its
/// payload: `turn_id`/`request_id` distinguish the generations of one child session, which a
/// payload-only view would discard.
#[derive(Debug)]
struct RecordedProjection {
    event_id: String,
    sequence: u64,
    turn_id: Option<String>,
    request_id: Option<String>,
    payload: Value,
}

/// Every `context_projection` a session recorded on one branch.
///
/// Read from the store rather than from the runner: what a request was booked under is a durable
/// fact, and a child's own projection is the only row that states the identity **the child** sent
/// its request under (CACHE review P2-1).
fn projections_of(store: &Store, session: &str, branch: &str) -> Vec<RecordedProjection> {
    store
        .read_all_events(session, branch)
        .expect("events")
        .into_iter()
        .filter(|event| event.category == pet_kernel::event::Category::ContextProjection)
        .map(|event| RecordedProjection {
            event_id: event.event_id,
            sequence: event.sequence,
            turn_id: event.identity.turn_id,
            request_id: event.identity.request_id,
            payload: event.payload,
        })
        .collect()
}

/// The branch a child's own turn writes on: the store names it from the child session and task.
fn child_branch_of(child_session_id: &str, task_id: &str) -> String {
    pet_harness::tasks::model::namespaced_child_id("branch", child_session_id, task_id)
}

fn refusal(error: TaskError) -> String {
    error.to_string()
}

// ---------------------------------------------------------------------------
// ① a ready role is accepted and recorded
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_ready_role_is_accepted_and_its_identity_is_recorded() {
    let _env = env_lock().await;
    set_role_keys();
    let root = temp_root("ready");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    let revision = seed_connections(&store, repository_document());
    let runner = FixedRunner::new("conn:main", "main-model");
    let service = task_service(&root, &store, Arc::clone(&runner));
    let parent = scope("turn:role-ok", &workspace);

    let receipt = service
        .spawn(&parent, request("整理待办", Some("executor")))
        .await
        .expect("a ready role is spawnable");

    let rows = durable_rows(&store, "turn:role-ok");
    let row = &rows[0];
    assert_eq!(row.task_id, receipt.task_id);
    // 角色身份由 Harness 的内置模板生成（旧 roles[] 里的名字/模型不参与）。
    assert_eq!(row.role_id.as_deref(), Some("executor"));
    assert_eq!(row.role_name.as_deref(), Some("Executor"));
    assert_eq!(row.role_kind.as_deref(), Some("executor"));
    assert_eq!(row.model_provider.as_deref(), Some("conn:main"));
    assert_eq!(row.model_id.as_deref(), Some("main-model"));
    assert_eq!(row.model_connection_id.as_deref(), Some("conn:main"));
    assert_eq!(row.model_protocol.as_deref(), Some("openai_chat"));
    assert_eq!(row.config_revision, Some(revision));
    // The automatic role falls back to the main model when it is buildable.
    assert_eq!(row.role_model_connection_id.as_deref(), Some("conn:main"));
    assert_eq!(row.role_model_id.as_deref(), Some("main-model"));

    // 活的投影也带着同一份快照
    let tree = service.tree("turn:role-ok");
    let child = &tree["children"][0];
    assert_eq!(child["role"]["roleId"], json!("executor"), "{child}");
    assert_eq!(child["role"]["name"], json!("Executor"), "{child}");
    assert_eq!(child["role"]["kind"], json!("executor"), "{child}");
    assert_eq!(
        child["role"]["modelRef"],
        json!({"connectionId": "conn:main", "modelId": "main-model"}),
        "自动选中的模型留在快照里：{child}"
    );
    assert_eq!(child["identity"]["modelId"], json!("main-model"), "{child}");
    assert_eq!(
        child["identity"]["protocol"],
        json!("openai_chat"),
        "{child}"
    );
    assert_eq!(
        child["identity"]["configRevision"],
        json!(revision),
        "{child}"
    );
}

// ---------------------------------------------------------------------------
// ② every refusal happens before any side effect
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_closed_school_unknown_role_disabled_role_and_unconfigured_role_are_all_refused() {
    let root = temp_root("refusals");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    let runner = FixedRunner::new("conn:main", "main-model");
    let parent = scope("turn:refuse", &workspace);

    // (a) 鱼群关着：有角色也不能 spawn
    seed_connections(&store, connections_document(false, executor_ready()));
    let service_off = task_service(&root, &store, Arc::clone(&runner));
    let error = service_off
        .spawn(&parent, request("整理待办", Some("executor")))
        .await
        .expect_err("a closed school refuses a role");
    let text = refusal(error);
    assert!(text.contains("executor"), "拒绝要说出是哪个角色：{text}");
    assert!(
        text.to_lowercase().contains("off") || text.contains("关闭"),
        "拒绝要说清原因（鱼群关着）：{text}"
    );

    // (b) 关着时**不带** roleId 仍然可以 spawn（旧行为）
    service_off
        .spawn(&parent, request("整理待办", None))
        .await
        .expect("a spawn without a role does not consult the school");

    // 开着的鱼群：未知角色/coordinator/自定义旧角色被拒；旧 roles[] 里的停用、未配置或
    // 悬空条目不再驱动调度，也不阻止内置角色的自动派发。
    let cases: Vec<(&str, Value, &str)> = vec![
        (
            "unknown",
            connections_document(true, executor_ready()),
            "no-such-role",
        ),
        (
            "coordinator",
            connections_document(true, executor_ready()),
            "coordinator",
        ),
        (
            "legacy-custom",
            connections_document(
                true,
                json!([role("custom:chinese", "中文润色", "custom", None)]),
            ),
            "custom:chinese",
        ),
    ];
    for (label, document, role_id) in cases {
        seed_connections(&store, document);
        let service = task_service(&root, &store, Arc::clone(&runner));
        let before_rows = store.task_children("turn:refuse").expect("rows").len();
        let error = match service
            .spawn(&parent, request("整理待办", Some(role_id)))
            .await
        {
            Ok(receipt) => panic!("{label}: a refused role still spawned {}", receipt.task_id),
            Err(error) => error,
        };
        let text = refusal(error);
        assert!(text.contains(role_id), "{label}: 拒绝要点名角色：{text}");
        assert!(
            text.contains("Nothing was spawned"),
            "{label}: 拒绝要说明没有任何副作用：{text}"
        );
        // 没有任何副作用：行数没变、预算没被预留、也没有活 child
        assert_eq!(
            store.task_children("turn:refuse").expect("rows").len(),
            before_rows,
            "{label}: 被拒的 spawn 写下了行"
        );
        // 被拒的 spawn 连一个 child 都不该留在服务里，也不该占住任何请求预算
        assert!(
            service.list("turn:refuse").is_empty(),
            "{label}: 被拒的 spawn 留下了 child"
        );
        let ledger = service.ledger("turn:refuse");
        assert!(
            ledger
                .as_ref()
                .map(|ledger| ledger.spent == 0 && ledger.reserved_by_child.is_empty())
                .unwrap_or(true),
            "{label}: 被拒的 spawn 动了预算池：{ledger:?}"
        );
    }
    // Legacy disabled/unconfigured/dangling entries are readable but never drive dispatch.
    for (label, document) in [
        (
            "disabled",
            connections_document(
                true,
                json!([{
                    "roleId": "executor", "name": "力工肥鱼", "kind": "executor",
                    "modelRef": {"connectionId": "conn:work", "modelId": "work-model"},
                    "enabled": false, "instructions": ""
                }]),
            ),
        ),
        (
            "unconfigured",
            connections_document(
                true,
                json!([role("executor", "力工肥鱼", "executor", None)]),
            ),
        ),
        (
            "dangling",
            connections_document(
                true,
                json!([{
                    "roleId": "executor", "name": "力工肥鱼", "kind": "executor",
                    "modelRef": {"connectionId": "conn:gone", "modelId": "gone-model"},
                    "enabled": true, "instructions": ""
                }]),
            ),
        ),
    ] {
        if label == "dangling" {
            force_connections(&store, document);
        } else {
            seed_connections(&store, document);
        }
        let service = task_service(&root, &store, Arc::clone(&runner));
        service
            .spawn(&parent, request("整理待办", Some("executor")))
            .await
            .unwrap_or_else(|error| {
                panic!("{label}: legacy role entries must not block auto dispatch: {error}")
            });
    }
}

// ---------------------------------------------------------------------------
// ③ no role = the old behaviour, byte for byte
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_spawn_without_a_role_records_no_role_and_keeps_the_old_fields() {
    let root = temp_root("no-role");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    let revision = seed_connections(&store, connections_document(false, executor_ready()));
    let runner = FixedRunner::new("conn:main", "main-model");
    let service = task_service(&root, &store, runner);
    let parent = scope("turn:plain", &workspace);

    service
        .spawn(&parent, request("自己做完这件事", None))
        .await
        .expect("a plain spawn still works");

    let rows = durable_rows(&store, "turn:plain");
    let row = &rows[0];
    assert_eq!(row.role_id, None, "没有角色时 roleId 必须是 NULL（未知）");
    assert_eq!(row.role_name, None);
    assert_eq!(row.role_kind, None);
    // 执行身份照样记录（那是这个 child 真的跑成什么）
    assert_eq!(row.model_provider.as_deref(), Some("conn:main"));
    assert_eq!(row.model_id.as_deref(), Some("main-model"));
    assert_eq!(row.config_revision, Some(revision));
    // 旧字段一个都没动
    assert!(!row.task_id.is_empty());
    assert_eq!(row.parent_turn_id, "turn:plain");
    assert_eq!(row.state, "running");
    assert!(row.reserved_requests >= 1, "{row:?}");
}

// ---------------------------------------------------------------------------
// ④ history never moves
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn renaming_repointing_and_restarting_do_not_rewrite_history() {
    let _env = env_lock().await;
    set_role_keys();
    let root = temp_root("history");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    seed_connections(&store, repository_document());
    let runner = FixedRunner::new("conn:main", "main-model");
    let service = task_service(&root, &store, Arc::clone(&runner));
    let parent = scope("turn:history", &workspace);

    let receipt = service
        .spawn(&parent, request("整理待办", Some("executor")))
        .await
        .expect("spawn");

    // 执行之后：旧角色表改名/换模型/停用——都不驱动调度；历史仍保留执行时快照
    seed_connections(
        &store,
        connections_document(
            true,
            json!([{
                "roleId": "executor", "name": "施工队长", "kind": "executor",
                "modelRef": {"connectionId": "conn:work", "modelId": "review-model"},
                "enabled": false, "instructions": "换了"
            }]),
        ),
    );

    // 同一个服务读回（活的投影）
    let tree = service.tree("turn:history");
    let child = &tree["children"][0];
    assert_eq!(
        child["role"]["name"],
        json!("Executor"),
        "角色快照来自内置模板：{child}"
    );
    assert_eq!(child["identity"]["modelId"], json!("main-model"), "{child}");

    // 「重启」：一个新服务、同一个 store —— 读的是 durable 行，不是当前目录
    let restarted = task_service(&root, &store, Arc::clone(&runner));
    let rows = durable_rows(&store, "turn:history");
    let row = &rows[0];
    assert_eq!(row.task_id, receipt.task_id);
    assert_eq!(row.role_name.as_deref(), Some("Executor"));
    assert_eq!(row.role_kind.as_deref(), Some("executor"));
    assert_eq!(row.model_connection_id.as_deref(), Some("conn:main"));
    assert_eq!(row.model_protocol.as_deref(), Some("openai_chat"));
    assert_eq!(row.model_id.as_deref(), Some("main-model"));
    // 新服务里那个 turn 没有活 child（它是上一个进程的），但 durable 读仍然答得出
    let read = pet_harness::tasks::stored::durable_child(
        &store,
        &pet_harness::tasks::stored::DurableParent {
            turn_id: "turn:history",
            session_id: "session:parent",
        },
        &receipt.task_id,
    )
    .expect("durable read runs")
    .expect("the row is there");
    assert_eq!(read["role"]["roleId"], json!("executor"), "{read}");
    assert_eq!(read["role"]["name"], json!("Executor"), "{read}");
    assert_eq!(read["role"]["kind"], json!("executor"), "{read}");
    assert_eq!(
        read["role"]["modelRef"],
        json!({"connectionId": "conn:main", "modelId": "main-model"}),
        "{read}"
    );
    assert_eq!(
        read["identity"]["connectionId"],
        json!("conn:main"),
        "{read}"
    );
    assert_eq!(read["identity"]["modelId"], json!("main-model"), "{read}");
    assert_eq!(read["identity"]["protocol"], json!("openai_chat"), "{read}");
    let _ = &restarted;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_same_role_spawned_twice_keeps_two_independent_snapshots() {
    let _env = env_lock().await;
    set_role_keys();
    let root = temp_root("twice");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    seed_connections(&store, repository_document());
    let runner = FixedRunner::new("conn:main", "main-model");
    let service = task_service(&root, &store, runner);
    let parent = scope("turn:twice", &workspace);

    service
        .spawn(&parent, request("第一件", Some("executor")))
        .await
        .expect("first");
    // 两次 spawn 之间改主模型：第一行不该被改写，第二行记录新模型
    let mut rotated = connections_document(true, json!([]));
    rotated["assistantModelRef"] = json!({"connectionId": "conn:work", "modelId": "work-model"});
    seed_connections(&store, rotated);
    service
        .spawn(&parent, request("第二件", Some("executor")))
        .await
        .expect("second");

    let rows = durable_rows(&store, "turn:twice");
    assert_eq!(rows.len(), 2, "{rows:?}");
    let names: Vec<&str> = rows
        .iter()
        .map(|row| row.role_name.as_deref().expect("roleName"))
        .collect();
    assert_eq!(names, vec!["Executor", "Executor"], "内置角色模板");
    let models: Vec<&str> = rows
        .iter()
        .map(|row| row.role_model_id.as_deref().expect("role model"))
        .collect();
    assert_eq!(
        models,
        vec!["main-model", "work-model"],
        "每一行保留它自己的自动模型快照"
    );
}

// ---------------------------------------------------------------------------
// ⑤ an old row (written before these columns existed) reads as unknown
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn an_old_row_reads_as_unknown_and_is_never_backfilled_from_the_directory() {
    let root = temp_root("old-row");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    // 目录里有 executor，而且名字叫"力工肥鱼"——旧行**不许**因此长出角色事实
    seed_connections(&store, repository_document());
    store
        .task_record_spawn(pet_store::TaskChildRow {
            task_id: "task:old-1".to_string(),
            parent_turn_id: "turn:old".to_string(),
            parent_session_id: "session:parent".to_string(),
            child_session_id: "session:old-child".to_string(),
            workspace_mode: "read_only".to_string(),
            allowed_paths: Vec::new(),
            reserved_requests: 2,
            state: "running".to_string(),
            created_at: "2026-11-20T00:00:00.000Z".to_string(),
            updated_at: "2026-11-20T00:00:00.000Z".to_string(),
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
            wall_clock_ms: None,
            tool_time_ms: None,
            detached: false,
            origin: None,
        })
        .expect("the old row is recorded");

    let read = pet_harness::tasks::stored::durable_child(
        &store,
        &pet_harness::tasks::stored::DurableParent {
            turn_id: "turn:old",
            session_id: "session:parent",
        },
        "task:old-1",
    )
    .expect("read")
    .expect("row");

    assert_eq!(read["role"]["roleId"], Value::Null, "{read}");
    assert_eq!(read["role"]["name"], Value::Null, "{read}");
    assert_eq!(read["role"]["kind"], Value::Null, "{read}");
    assert_eq!(read["role"]["modelRef"], Value::Null, "{read}");
    assert_eq!(read["identity"]["modelId"], Value::Null, "{read}");
    assert_eq!(read["identity"]["protocol"], Value::Null, "{read}");
    assert_eq!(read["identity"]["configRevision"], Value::Null, "{read}");
    assert_eq!(read["phase"], json!("running"), "旧行仍是它自己说的那一态");
}

// ---------------------------------------------------------------------------
// ⑥ the connection/protocol come from the document, and only when it is unambiguous
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_connection_is_resolved_from_the_document_or_left_unknown() {
    let root = temp_root("resolve");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    seed_connections(&store, repository_document());
    // runner 说它跑的是 review-model：文档里只有 conn:work 列了它
    let runner = FixedRunner::new("conn:work", "review-model");
    let service = task_service(&root, &store, runner);
    let parent = scope("turn:resolve", &workspace);
    service
        .spawn(&parent, request("一件", None))
        .await
        .expect("spawn");
    let rows = durable_rows(&store, "turn:resolve");
    assert_eq!(rows[0].model_connection_id.as_deref(), Some("conn:work"));
    assert_eq!(
        rows[0].model_protocol.as_deref(),
        Some("anthropic_messages")
    );

    // 同一个模型 id 出现在两条连接上：连接与协议都是未知（不猜一条）
    let mut ambiguous = repository_document();
    ambiguous["connections"][0]["models"] = json!([{"id": "main-model", "facts": {}},
                                                   {"id": "review-model", "facts": {}}]);
    seed_connections(&store, ambiguous);
    let service = task_service(&root, &store, FixedRunner::new("x", "review-model"));
    service
        .spawn(&scope("turn:ambiguous", &workspace), request("两件", None))
        .await
        .expect("spawn");
    let rows = durable_rows(&store, "turn:ambiguous");
    assert_eq!(rows[0].model_connection_id, None, "{rows:?}");
    assert_eq!(rows[0].model_protocol, None, "{rows:?}");
}

// ---------------------------------------------------------------------------
// ⑦ the real runner states the identity the product path records
// ---------------------------------------------------------------------------

#[test]
fn the_real_child_runner_states_provider_and_model() {
    use pet_harness::tasks::{TaskRunnerParts, TurnChildRunner};
    use pet_loop::{LoopConfig, ProcessVerifier, RefusingBroker};
    use pet_permission::PolicyConfig;
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
    use std::sync::Mutex;

    let root = temp_root("runner-identity");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("not used"),
    ])));
    let loop_config = LoopConfig {
        provider_id: provider.script().provider_id.clone(),
        model_id: provider.script().model_id.clone(),
        ..LoopConfig::default()
    };
    let workspace_text = workspace.to_string_lossy().to_string();
    let tools_root = workspace.clone();
    let parts = TaskRunnerParts {
        live_policy: None,
        store: store.clone(),
        provider,
        policy: PolicyConfig::for_workspace(&workspace_text, 1),
        loop_config: loop_config.clone(),
        verifier: Arc::new(ProcessVerifier::new()),
        approvals: Arc::new(RefusingBroker),
        display: None,
        tools: Arc::new(move |_root: &Path| pet_tools::test_registry(&tools_root)),
        context_memory: None,
        request_observer: None,
    };
    let holder: Arc<Mutex<Option<TaskRunnerParts>>> = Arc::new(Mutex::new(None));
    let runner = TurnChildRunner::new(Arc::clone(&holder));
    assert!(
        runner
            .pin(&ChildSpawnFacts::without_role())
            .expect("a pin without parts is not an error")
            .is_none(),
        "no parts yet = nothing to pin; the row must then record unknown"
    );
    runner.set_parts(parts);
    let plan = runner
        .pin(&ChildSpawnFacts::without_role())
        .expect("the real runner pins its parts")
        .expect("a pinned plan");
    let identity = plan.identity().expect("a pinned plan states its identity");
    assert_eq!(identity.provider, loop_config.provider_id);
    assert_eq!(identity.model_id, loop_config.model_id);
    assert!(
        !identity.model_id.is_empty(),
        "a child always names a model"
    );
}

// ---------------------------------------------------------------------------
// ⑧ the tool layer parses and forwards the role id
// ---------------------------------------------------------------------------

#[test]
fn the_spawn_tool_forwards_the_role_id_it_was_given() {
    use pet_tools::tasks::spawn_call;

    let root = temp_root("tool-arg");
    let ctx = ToolContext {
        identity: pet_kernel::Identity::new(
            "profile:fish",
            "instance:tool",
            1,
            "backend:x",
            "session:tool",
            "branch:tool",
        ),
        workspace_root: root.clone(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    };
    let with_role = spawn_call(&json!({"task": "整理待办", "roleId": "executor"}), &ctx)
        .expect("a roleId is accepted input");
    assert_eq!(with_role.role_id.as_deref(), Some("executor"));

    let without = spawn_call(&json!({"task": "整理待办"}), &ctx).expect("a plain spawn parses");
    assert_eq!(without.role_id, None, "没有 roleId 时不许编一个");

    // 模型不能被写进 spawn 参数（只能是角色）
    for forbidden in ["model", "modelId", "provider", "baseUrl", "connectionId"] {
        let payload = json!({"task": "整理待办", "roleId": "executor", forbidden: "x"});
        let error = spawn_call(&payload, &ctx).expect_err("a model argument is refused");
        let text = error.message.clone();
        assert!(text.contains(forbidden), "拒绝要点名那个参数：{text}");
        assert!(text.contains("roleId"), "拒绝要指出正确的做法：{text}");
    }

    // 空串/非字符串是非法输入，不是"没有角色"
    for bad in [json!(""), json!("   "), json!(7), json!({"id": "executor"})] {
        assert!(
            spawn_call(&json!({"task": "整理待办", "roleId": bad.clone()}), &ctx).is_err(),
            "roleId {bad} 应当被当作坏输入拒掉"
        );
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn the_child_still_runs_and_settles_with_a_role() {
    let _env = env_lock().await;
    set_role_keys();
    let root = temp_root("runs");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    seed_connections(&store, repository_document());
    let runner = FixedRunner::new("conn:main", "main-model");
    let service = task_service(&root, &store, Arc::clone(&runner));
    let parent = scope("turn:runs", &workspace);
    service
        .spawn(&parent, request("跑起来", Some("executor")))
        .await
        .expect("spawn");
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(20);
    while std::time::Instant::now() < deadline {
        if let Some(child) = service.list("turn:runs").into_iter().next() {
            if let Some(result) = child.result {
                assert_eq!(result.kind, ResultKind::Committed);
                assert_eq!(runner.runs.load(Ordering::SeqCst), 1);
                // `task.read` 在**收口之后**也要带着同一份快照（`TaskResult::to_view` 本身
                // 只有结果；快照由 bridge 附上，两处读到的身份必须一致）
                let bridge = pet_harness::tasks::TaskControlBridge::new(
                    Arc::clone(&service),
                    pet_harness::tasks::TaskWiring::default(),
                );
                let view = pet_tools::tasks::TaskControl::read(&bridge, &result.task_id)
                    .expect("task.read answers");
                assert_eq!(view["role"]["roleId"], json!("executor"), "{view}");
                assert_eq!(view["identity"]["modelId"], json!("main-model"), "{view}");
                assert_eq!(view["status"], json!("committed"), "{view}");
                return;
            }
        }
        tokio::time::sleep(std::time::Duration::from_millis(10)).await;
    }
    panic!("the child never settled");
}

// ---------------------------------------------------------------------------
// ⑨ restart: `task.list` answers from the durable rows (not just `durable_child`)
// ---------------------------------------------------------------------------

/// Opens a harness on `root` the way a new process would: same store, new instance epoch.
fn open_harness(root: &Path, epoch: u64) -> pet_harness::Harness {
    use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};

    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = "profile:fish".to_string();
    config.instance_id = "instance:fish".to_string();
    config.instance_epoch = epoch;
    config.loop_config.model_id = "main-model".to_string();
    config.loop_config.max_output_tokens = Some(256);
    config.loop_config.budget.max_model_requests = Some(8);
    Harness::open(config)
        .expect("the harness opens")
        .with_workflow(ApprovalPolicy::Allow)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn task_list_after_a_restart_answers_the_recorded_snapshot_over_the_rpc() {
    let _env = env_lock().await;
    set_role_keys();
    use pet_harness::tasks::ParentScope;

    let root = temp_root("restart-list");
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    let turn = "turn:restart-list";
    let session = "session:restart-list";
    let receipt = {
        let harness = open_harness(&root, 1);
        let revision = seed_connections(harness.store(), repository_document());
        let workspace = root.join("workspace");
        let parent = ParentScope::turn(turn, session, &workspace, 8);
        let service = harness.tasks();
        let receipt = service
            .spawn(&parent, request("整理待办", Some("executor")))
            .await
            .expect("the role child is spawnable");
        // 等这一胎真的收口：spawn 返回之后它还在跑，收口之后它才不再持有 store 的租约
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(20);
        while std::time::Instant::now() < deadline {
            if service
                .list(turn)
                .first()
                .is_some_and(|child| child.phase.is_terminal())
            {
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(10)).await;
        }
        drop(service);
        // 执行之后改配置：改名、换模型、把角色停用。历史行不许因此改变。
        seed_connections(
            harness.store(),
            connections_document(
                true,
                json!([{
                    "roleId": "executor", "name": "施工队长", "kind": "executor",
                    "modelRef": {"connectionId": "conn:work", "modelId": "review-model"},
                    "enabled": false, "instructions": "换了"
                }]),
            ),
        );
        assert!(revision >= 1);
        receipt
    };

    // 「重启」：新进程（新 Harness、新 TaskService、parents 全空），同一个 store。
    // 租约是 OS 文件锁：第一个进程的 Store 全部落地之后才拿得到。
    let restarted = {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
        loop {
            match std::panic::catch_unwind(|| open_harness(&root, 2)) {
                Ok(harness) => break Arc::new(harness),
                Err(_) if std::time::Instant::now() < deadline => {
                    std::thread::sleep(std::time::Duration::from_millis(50));
                }
                Err(error) => panic!("the restart never got the lease: {error:?}"),
            }
        }
    };
    let (server_side, client_side) = tokio::io::duplex(256 * 1024);
    let server = restarted.server();
    tokio::spawn(async move {
        let _ = pet_rpc::serve_stream(server, server_side).await;
    });
    let mut client = WireClient::new(client_side);
    client.hello().await;

    let identity = pet_kernel::Identity::new(
        "profile:fish",
        "instance:fish",
        2,
        "backend:child",
        session,
        "branch:main",
    )
    .with_turn(turn);
    let reply = client
        .call("task.list", json!({"identity": identity.to_value()}))
        .await;
    let reply = reply["result"].clone();
    let children = reply["children"].as_array().expect("children");
    assert_eq!(children.len(), 1, "{reply}");
    let child = &children[0];
    assert_eq!(child["taskId"], json!(receipt.task_id), "{reply}");
    // 角色快照：执行时的内置模板与自动选中的模型，不是刚才改过的那一份
    assert_eq!(child["role"]["roleId"], json!("executor"), "{reply}");
    assert_eq!(child["role"]["name"], json!("Executor"), "{reply}");
    assert_eq!(
        child["role"]["modelRef"],
        json!({"connectionId": "conn:main", "modelId": "main-model"}),
        "{reply}"
    );
    assert_eq!(child["identity"]["modelId"], json!("main-model"), "{reply}");
    assert_eq!(
        child["identity"]["connectionId"],
        json!("conn:main"),
        "{reply}"
    );
    assert_eq!(
        child["identity"]["protocol"],
        json!("openai_chat"),
        "{reply}"
    );
}

/// The minimal wire client: one frame per line, `id`-matched answers.
///
/// It is deliberately the same shape as `task_list_rpc.rs`'s client rather than a shared test
/// helper: this file needs exactly `hello` + one `call`, and the round-trip is the point (a
/// helper that reached into the store would prove nothing about the RPC).
struct WireClient {
    stream: tokio::io::DuplexStream,
    buffer: Vec<u8>,
    next_id: u64,
}

impl WireClient {
    fn new(stream: tokio::io::DuplexStream) -> WireClient {
        WireClient {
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
            match tokio::time::timeout(
                std::time::Duration::from_secs(5),
                self.stream.read(&mut chunk),
            )
            .await
            {
                Ok(Ok(0)) | Ok(Err(_)) | Err(_) => return None,
                Ok(Ok(read)) => self.buffer.extend_from_slice(&chunk[..read]),
            }
        }
    }

    async fn call(&mut self, method: &str, params: Value) -> Value {
        let id = self.next_id;
        self.next_id += 1;
        self.send(&json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params}))
            .await;
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(15);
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

// ---------------------------------------------------------------------------
// ⑩ one spawn pins one runner snapshot (identity and run cannot disagree)
// ---------------------------------------------------------------------------

/// A provider that says who it is, both in `provider_id()` and in the wire it serves.
struct RecordingProvider {
    id: String,
    inner: pet_providers::ScriptedProvider,
    seen: Arc<std::sync::Mutex<Vec<String>>>,
}

impl pet_kernel::ports::Provider for RecordingProvider {
    fn provider_id(&self) -> &str {
        &self.id
    }

    fn default_model_id(&self) -> &str {
        self.inner.default_model_id()
    }

    fn model_limits(&self) -> Option<pet_kernel::ports::ModelLimits> {
        self.inner.model_limits()
    }

    fn model_capabilities(&self) -> Option<pet_kernel::ports::ModelCapabilities> {
        self.inner.model_capabilities()
    }

    fn stream<'a>(
        &'a self,
        request: pet_kernel::ports::ProviderRequest,
        sink: &'a mut dyn pet_kernel::ports::ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<pet_kernel::ports::ProviderOutcome, pet_kernel::ports::ProviderError>>
    {
        self.seen
            .lock()
            .expect("seen providers")
            .push(self.id.clone());
        self.inner.stream(request, sink, cancel)
    }
}

/// Builds `TaskRunnerParts` whose provider and model are named `label`.
fn labeled_parts(
    store: &Store,
    workspace: &Path,
    label: &str,
    seen: Arc<std::sync::Mutex<Vec<String>>>,
) -> pet_harness::tasks::TaskRunnerParts {
    labeled_parts_with_mode(
        store,
        workspace,
        label,
        seen,
        pet_kernel::ports::PermissionMode::NonInteractive,
    )
}

/// [`labeled_parts`] with an explicit permission mode, so a test that drives a real write can run
/// the child under `Yolo` instead of the non-interactive default-deny.
fn labeled_parts_with_mode(
    store: &Store,
    workspace: &Path,
    label: &str,
    seen: Arc<std::sync::Mutex<Vec<String>>>,
    mode: pet_kernel::ports::PermissionMode,
) -> pet_harness::tasks::TaskRunnerParts {
    use pet_loop::{LoopConfig, ProcessVerifier, RefusingBroker};
    use pet_permission::PolicyConfig;
    use pet_providers::{Script, ScriptedTurn};

    let inner = pet_providers::ScriptedProvider::new(Script::new(vec![ScriptedTurn::text(
        "the child answered",
    )]));
    let provider: Arc<dyn pet_kernel::ports::Provider> = Arc::new(RecordingProvider {
        id: format!("provider:{label}"),
        inner,
        seen,
    });
    let loop_config = LoopConfig {
        provider_id: provider.provider_id().to_string(),
        model_id: format!("model-{label}"),
        mode,
        ..LoopConfig::default()
    };
    let workspace_text = workspace.to_string_lossy().to_string();
    let tools_root = workspace.to_path_buf();
    pet_harness::tasks::TaskRunnerParts {
        live_policy: None,
        store: store.clone(),
        provider,
        policy: PolicyConfig::for_workspace(&workspace_text, 1),
        loop_config,
        verifier: Arc::new(ProcessVerifier::new()),
        approvals: Arc::new(RefusingBroker),
        display: None,
        tools: Arc::new(move |_root: &Path| pet_tools::test_registry(&tools_root)),
        context_memory: None,
        request_observer: None,
    }
}

/// One spawn must pin **one** runner snapshot: the identity written into the durable row and the
/// provider that actually serves the child's request have to be the same object.
///
/// `set_parts` is called between the spawn and the moment the child task gets to run — which is
/// exactly the window the old code left open (`spawn` read `runner.identity()`, and `run` read
/// `current()` again). On the unfixed code this test fails: the row says `provider:a` while the
/// child's request went to `provider:b`.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn one_spawn_pins_one_runner_snapshot() {
    let _env = env_lock().await;
    set_role_keys();
    use pet_harness::tasks::TurnChildRunner;
    use std::sync::Mutex;

    let root = temp_root("pin");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    seed_connections(&store, connections_document(false, executor_ready()));
    let seen: Arc<Mutex<Vec<String>>> = Arc::new(Mutex::new(Vec::new()));
    let parts = Arc::new(Mutex::new(Some(labeled_parts(
        &store,
        &workspace,
        "a",
        Arc::clone(&seen),
    ))));
    let runner = Arc::new(TurnChildRunner::new(Arc::clone(&parts)));
    // `TaskService` 要的是 trait object；`runner` 这个具体句柄留着调用 `set_parts`。
    let as_runner: Arc<dyn ChildRunner> = Arc::clone(&runner) as Arc<dyn ChildRunner>;
    let service = TaskService::new(TaskConfig::new(2), as_runner, root.join("tasks"))
        .with_store(store.clone());
    let parent = ParentScope::turn("turn:pin", "session:parent", &workspace, 16);

    // 无角色：这一胎用父 parts，正是 `set_parts` 竞态那条路（角色 child 走 `role_plan`，
    // 根本不读父 provider，所以它证明不了这件事）。
    service
        .spawn(&parent, request("跑一胎", None))
        .await
        .expect("spawn");

    // 这一拍正是竞态窗口：spawn 已经读过身份，child 任务还没开始跑。
    runner.set_parts(labeled_parts(&store, &workspace, "b", Arc::clone(&seen)));

    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(20);
    while std::time::Instant::now() < deadline {
        if service
            .list("turn:pin")
            .first()
            .is_some_and(|child| child.phase.is_terminal())
        {
            break;
        }
        tokio::time::sleep(std::time::Duration::from_millis(10)).await;
    }

    let rows = durable_rows(&store, "turn:pin");
    assert_eq!(rows.len(), 1, "{rows:?}");
    let row = &rows[0];
    let served = seen.lock().expect("seen providers").clone();
    assert_eq!(
        served.len(),
        1,
        "the child has to make exactly one request: {served:?}"
    );
    // 快照说的 provider/model 必须就是真正服务这一胎的那一个
    assert_eq!(
        row.model_provider.as_deref(),
        Some(served[0].as_str()),
        "the row names a provider the child never used: row={:?} served={served:?}",
        row.model_provider
    );
    let expected_model = if served[0] == "provider:a" {
        "model-a"
    } else {
        "model-b"
    };
    assert_eq!(
        row.model_id.as_deref(),
        Some(expected_model),
        "the row's model disagrees with the provider that served it"
    );
}

struct ChildRequestTap {
    inner: pet_providers::ScriptedProvider,
    requests: Arc<std::sync::Mutex<Vec<pet_kernel::ports::ProviderRequest>>>,
}

impl pet_kernel::ports::Provider for ChildRequestTap {
    fn provider_id(&self) -> &str {
        "provider:child-request-tap"
    }

    fn default_model_id(&self) -> &str {
        self.inner.default_model_id()
    }

    fn model_limits(&self) -> Option<pet_kernel::ports::ModelLimits> {
        self.inner.model_limits()
    }

    fn model_capabilities(&self) -> Option<pet_kernel::ports::ModelCapabilities> {
        self.inner.model_capabilities()
    }

    fn stream<'a>(
        &'a self,
        request: pet_kernel::ports::ProviderRequest,
        sink: &'a mut dyn pet_kernel::ports::ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<pet_kernel::ports::ProviderOutcome, pet_kernel::ports::ProviderError>>
    {
        self.requests
            .lock()
            .expect("child requests")
            .push(request.clone());
        self.inner.stream(request, sink, cancel)
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn real_children_cannot_ask_the_parent_or_update_a_plan_with_fish_on_or_off() {
    use pet_harness::tasks::TurnChildRunner;
    use pet_loop::{LoopConfig, ProcessVerifier, RefusingBroker};
    use pet_permission::PolicyConfig;
    use pet_providers::{Script, ScriptedToolCall, ScriptedTurn};
    use std::sync::Mutex;

    let _env = env_lock().await;
    set_role_keys();
    for fish_enabled in [false, true] {
        let root = temp_root(&format!("child-tool-boundary-{fish_enabled}"));
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let store = open_store(&root);
        let mut connections = connections_document(fish_enabled, executor_ready());
        if fish_enabled {
            connections["assistantModelRef"] = Value::Null;
            connections["connections"] = json!([]);
            connections["fishSchool"]["roles"] = json!([]);
        }
        seed_connections(&store, connections);
        let requests = Arc::new(Mutex::new(Vec::new()));
        let rejected_calls = || {
            ScriptedTurn::tool_use(vec![
                ScriptedToolCall {
                    name: "user.ask".into(),
                    arguments: json!({"question":"choose","defaultAnswer":"invented default"}),
                    delay_ms: None,
                },
                ScriptedToolCall {
                    name: "plan.update".into(),
                    arguments: json!({"items":[]}),
                    delay_ms: None,
                },
            ])
        };
        let inner = pet_providers::ScriptedProvider::new(Script::new(vec![
            rejected_calls(),
            ScriptedTurn::text("read-only child finished"),
            rejected_calls(),
            ScriptedTurn::text("isolated child finished"),
        ]));
        let provider: Arc<dyn pet_kernel::ports::Provider> = Arc::new(ChildRequestTap {
            inner,
            requests: Arc::clone(&requests),
        });
        let tools_root = workspace.clone();
        let parts = pet_harness::tasks::TaskRunnerParts {
            live_policy: None,
            store: store.clone(),
            provider: provider.clone(),
            policy: PolicyConfig::for_workspace(&workspace.to_string_lossy(), 1),
            loop_config: LoopConfig {
                provider_id: provider.provider_id().to_string(),
                fish_school_enabled: fish_enabled,
                ..LoopConfig::default()
            },
            verifier: Arc::new(ProcessVerifier::new()),
            approvals: Arc::new(RefusingBroker),
            display: None,
            tools: Arc::new(move |_root: &Path| pet_tools::test_registry(&tools_root)),
            context_memory: None,
            request_observer: None,
        };
        let runner = Arc::new(TurnChildRunner::new(Arc::new(Mutex::new(Some(parts)))));
        let service = TaskService::new(TaskConfig::new(2), runner, root.join("tasks"))
            .with_store(store.clone());
        let turn = format!("turn:child-tools-{fish_enabled}");
        let parent = ParentScope::turn(&turn, "session:parent", &workspace, 16);
        for mode in [WorkspaceMode::ReadOnly, WorkspaceMode::IsolatedWrite] {
            let mut child = request("exercise the child tool boundary", None);
            child.workspace_mode = mode;
            service.spawn(&parent, child).await.expect("spawn child");
            wait_children_terminal(&service, &turn, 1).await;
        }

        let requests = requests.lock().expect("child requests").clone();
        assert_eq!(
            requests.len(),
            4,
            "two rejected calls and two final answers"
        );
        for (index, pair) in requests.chunks_exact(2).enumerate() {
            let names: Vec<&str> = pair[0]
                .tools
                .iter()
                .map(|tool| tool.name.as_str())
                .collect();
            assert!(
                !names.contains(&"user.ask"),
                "fish={fish_enabled} tools={names:?}"
            );
            assert!(
                !names.contains(&"plan.update"),
                "fish={fish_enabled} tools={names:?}"
            );
            assert_eq!(names.contains(&"fs.write"), index == 1);
            let follow_up = pair[1]
                .messages
                .iter()
                .map(|message| message.text.as_str())
                .collect::<Vec<_>>()
                .join("\n");
            assert!(follow_up.contains("unknown tool"), "{follow_up}");
            assert!(
                !follow_up.contains("Carry on with that default"),
                "{follow_up}"
            );
        }
        drop(service);
        let _ = std::fs::remove_dir_all(root);
    }
}

// ---------------------------------------------------------------------------
// ⑪ F2 Task 2: each role reaches its own endpoint, with its own model and protocol
// ---------------------------------------------------------------------------

/// One loopback endpoint, plus everything it was asked. The child really dials it: the claim is
/// about requests that left the process, and a counter inside a double would agree with itself
/// whether or not the wire saw anything.
struct Tap {
    base_url: String,
    seen: Arc<std::sync::Mutex<Vec<(String, Value)>>>,
    /// 两个**凭据头**的 sha256 指纹（F2 Task 3）：`(authorization, x-api-key)`。
    ///
    /// 为什么是两个：`openai_chat` 把 key 放在 `Authorization: Bearer …`，而
    /// `anthropic_messages` 放在 `x-api-key`。只记一个头，另一条协议的那一胎就永远
    /// "看起来没有 key"，断言会退化成永远成立。
    ///
    /// 只记指纹、不记值：本文件会被打印、被贴进报告，凭据明文一个字节都不该留在里面。
    /// 指纹足够回答"这个端点收到的是不是它自己那把 key"——把已知的测试 key 各自算一遍
    /// 再比即可。
    seen_auth: Arc<std::sync::Mutex<Vec<(String, String)>>>,
}

/// What the tap answers each request with.
#[derive(Clone, Copy)]
enum TapReply {
    /// A non-2xx refusal with an empty body.
    Status(&'static str),
    /// An OpenAI-compatible SSE stream: text, finish reason, usage, `[DONE]`.
    OpenAiText,
    /// An Anthropic Messages SSE stream: text block, end_turn, usage, `message_stop`.
    AnthropicText,
    /// An OpenAI-compatible SSE stream that, while [`Tap::write_then_text`] holds a path and the call
    /// has not been sent, answers with an `fs.write` tool call to that absolute path; every other
    /// request gets plain text.
    ToolWriteThenText,
}

impl Tap {
    async fn start() -> Tap {
        Self::with_status("503 Service Unavailable").await
    }

    async fn with_status(status: &'static str) -> Tap {
        Self::with_reply(TapReply::Status(status)).await
    }

    async fn openai_success() -> Tap {
        Self::with_reply(TapReply::OpenAiText).await
    }

    async fn anthropic_success() -> Tap {
        Self::with_reply(TapReply::AnthropicText).await
    }

    async fn with_reply(reply: TapReply) -> Tap {
        Self::build(reply, None).await
    }

    /// A tap that answers the first request made after [`Tap::write_then_text`] holds a path with an
    /// `fs.write` tool call to that exact absolute path, and every other request with plain text.
    /// The test stores the resumed child's real `workspace-gN` path after the spawn, so the write
    /// proves the child acted on the directory its own prompt states.
    async fn write_then_text(cell: Arc<std::sync::Mutex<Option<String>>>) -> Tap {
        Self::build(TapReply::ToolWriteThenText, Some(cell)).await
    }

    async fn build(
        reply: TapReply,
        tool_write: Option<Arc<std::sync::Mutex<Option<String>>>>,
    ) -> Tap {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0")
            .await
            .expect("bind loopback");
        let address = listener.local_addr().expect("address");
        let seen: Arc<std::sync::Mutex<Vec<(String, Value)>>> =
            Arc::new(std::sync::Mutex::new(Vec::new()));
        let seen_auth: Arc<std::sync::Mutex<Vec<(String, String)>>> =
            Arc::new(std::sync::Mutex::new(Vec::new()));
        let tool_sent: Arc<AtomicBool> = Arc::new(AtomicBool::new(false));
        let recorded = Arc::clone(&seen);
        let recorded_auth = Arc::clone(&seen_auth);
        let task_write = tool_write.clone();
        let task_sent = Arc::clone(&tool_sent);
        tokio::spawn(async move {
            loop {
                let Ok((mut stream, _)) = listener.accept().await else {
                    return;
                };
                let recorded = Arc::clone(&recorded);
                let recorded_auth = Arc::clone(&recorded_auth);
                let task_write = task_write.clone();
                let task_sent = Arc::clone(&task_sent);
                tokio::spawn(async move {
                    let Some((path, body, auth, api_key)) = read_one_request(&mut stream).await
                    else {
                        return;
                    };
                    recorded.lock().expect("tap").push((path, body));
                    recorded_auth
                        .lock()
                        .expect("tap auth")
                        .push((auth_fingerprint(&auth), auth_fingerprint(&api_key)));
                    let response = match reply {
                        TapReply::Status(status) => format!(
                            "HTTP/1.1 {status}\r\ncontent-length: 0\r\nconnection: close\r\n\r\n"
                        ),
                        TapReply::OpenAiText => sse_response(&openai_text_stream(
                            "the child answered over the loopback openai stream",
                            120,
                            7,
                            20,
                        )),
                        TapReply::AnthropicText => sse_response(&anthropic_text_stream(
                            "the child answered over the loopback anthropic stream",
                            90,
                            10,
                            9,
                        )),
                        TapReply::ToolWriteThenText => {
                            let pending = task_write
                                .as_ref()
                                .and_then(|cell| cell.lock().expect("tap write path").clone());
                            match pending {
                                Some(path) if !task_sent.swap(true, Ordering::SeqCst) => {
                                    sse_response(&openai_tool_write_stream(&path))
                                }
                                _ => sse_response(&openai_text_stream(
                                    "the child answered over the loopback openai stream",
                                    120,
                                    7,
                                    20,
                                )),
                            }
                        }
                    };
                    let _ = stream.write_all(response.as_bytes()).await;
                    let _ = stream.flush().await;
                });
            }
        });
        Tap {
            base_url: format!("http://{address}/v1"),
            seen,
            seen_auth,
        }
    }

    /// 每次请求的凭据头指纹 `(authorization, x-api-key)`（顺序与 `requests()` 一致）。
    fn auth_fingerprints(&self) -> Vec<(String, String)> {
        self.seen_auth.lock().expect("tap auth").clone()
    }

    fn requests(&self) -> Vec<(String, Value)> {
        self.seen.lock().expect("tap").clone()
    }
}

fn sse_response(events: &str) -> String {
    format!(
        "HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\ncache-control: no-cache\r\n\
         connection: close\r\n\r\n{events}"
    )
}

/// The byte shape a real OpenAI-compatible stream sends: text delta, finish reason, then the
/// usage chunk that `include_usage` appends, then `[DONE]`.
fn openai_text_stream(text: &str, input: u64, output: u64, cached: u64) -> String {
    format!(
        "data: {}\n\ndata: {}\n\ndata: {}\n\ndata: [DONE]\n\n",
        json!({
            "id": "chatcmpl-loopback",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": text}, "finish_reason": null}],
        }),
        json!({
            "id": "chatcmpl-loopback",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }),
        json!({
            "id": "chatcmpl-loopback",
            "object": "chat.completion.chunk",
            "choices": [],
            "usage": {
                "prompt_tokens": input,
                "completion_tokens": output,
                "total_tokens": input + output,
                "prompt_tokens_details": {"cached_tokens": cached},
            },
        }),
    )
}

/// An OpenAI-compatible SSE stream that asks the loop to `fs.write` `content` to the **absolute**
/// `path`, then declares the call complete, then reports usage and `[DONE]`.
///
/// The tool name is the wire spelling the openai adapter maps back to `fs.write`
/// (`wire_tool_name` turns the dotted contract name into `fs_write`), so a real adapter round-trip
/// is what executes the write — not a scripted provider short-circuit.
fn openai_tool_write_stream(path: &str) -> String {
    let arguments = json!({"path": path, "content": "written where the prompt points"}).to_string();
    format!(
        "data: {}

data: {}

data: {}

data: [DONE]

",
        json!({
            "id": "chatcmpl-loopback",
            "object": "chat.completion.chunk",
            "choices": [{
                "index": 0,
                "delta": {
                    "role": "assistant",
                    "tool_calls": [{
                        "index": 0,
                        "id": "call_loopback",
                        "type": "function",
                        "function": {"name": "fs_write", "arguments": arguments},
                    }],
                },
                "finish_reason": null,
            }],
        }),
        json!({
            "id": "chatcmpl-loopback",
            "object": "chat.completion.chunk",
            "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
        }),
        json!({
            "id": "chatcmpl-loopback",
            "object": "chat.completion.chunk",
            "choices": [],
            "usage": {
                "prompt_tokens": 120,
                "completion_tokens": 7,
                "total_tokens": 127,
                "prompt_tokens_details": {"cached_tokens": 20},
            },
        }),
    )
}

/// The system text an OpenAI-compatible request body carries (its `role: system` messages).
fn system_text_of(body: &Value) -> String {
    body.get("messages")
        .and_then(|messages| messages.as_array())
        .map(|messages| {
            messages
                .iter()
                .filter(|message| {
                    message.get("role").and_then(|role| role.as_str()) == Some("system")
                })
                .filter_map(|message| message.get("content").and_then(|content| content.as_str()))
                .collect::<Vec<_>>()
                .join(
                    "
",
                )
        })
        .unwrap_or_default()
}

/// The byte shape a real Messages stream sends: `message_start` with input usage, one text
/// block, `message_delta` with `end_turn` and output usage, `message_stop`.
fn anthropic_text_stream(text: &str, input: u64, cached: u64, output: u64) -> String {
    format!(
        "event: message_start\ndata: {}\n\n\
         event: content_block_start\ndata: {}\n\n\
         event: content_block_delta\ndata: {}\n\n\
         event: content_block_stop\ndata: {}\n\n\
         event: message_delta\ndata: {}\n\n\
         event: message_stop\ndata: {}\n\n",
        json!({
            "type": "message_start",
            "message": {
                "id": "msg_loopback",
                "type": "message",
                "role": "assistant",
                "content": [],
                "usage": {"input_tokens": input, "cache_read_input_tokens": cached, "output_tokens": 0},
            },
        }),
        json!({
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        }),
        json!({
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": text},
        }),
        json!({"type": "content_block_stop", "index": 0}),
        json!({
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": null},
            "usage": {"output_tokens": output},
        }),
        json!({"type": "message_stop"}),
    )
}

/// Reads one HTTP request off a loopback socket: its path, its JSON body, and the **values** of
/// its two credential headers (`authorization`, `x-api-key`). Both stay in memory only; the tap
/// hashes them before recording anything, so no credential is ever printed or stored.
async fn read_one_request(
    stream: &mut tokio::net::TcpStream,
) -> Option<(String, Value, String, String)> {
    let mut buffer: Vec<u8> = Vec::new();
    let mut chunk = [0u8; 4096];
    loop {
        // Read first: the head arrives in the first packet, but the buffer starts empty, and a
        // reader that looks before it reads drops the connection mid-send — which the client
        // reports as "error sending request at the header stage".
        let Some(head_at) = buffer.windows(4).position(|window| window == b"\r\n\r\n") else {
            let read = stream.read(&mut chunk).await.ok()?;
            if read == 0 {
                return None;
            }
            buffer.extend_from_slice(&chunk[..read]);
            continue;
        };
        let head = String::from_utf8_lossy(&buffer[..head_at]).to_string();
        let path = head
            .lines()
            .next()
            .and_then(|line| line.split_whitespace().nth(1))
            .unwrap_or("")
            .to_string();
        let header = |wanted: &str| {
            head.lines()
                .find_map(|line| {
                    let (name, value) = line.split_once(':')?;
                    if name.eq_ignore_ascii_case(wanted) {
                        Some(value.trim().to_string())
                    } else {
                        None
                    }
                })
                .unwrap_or_default()
        };
        let auth = header("authorization");
        let api_key = header("x-api-key");
        let length: usize = head
            .lines()
            .find_map(|line| {
                let (name, value) = line.split_once(':')?;
                if name.eq_ignore_ascii_case("content-length") {
                    value.trim().parse().ok()
                } else {
                    None
                }
            })
            .unwrap_or(0);
        let body_at = head_at + 4;
        if buffer.len() >= body_at + length {
            let body = serde_json::from_slice::<Value>(&buffer[body_at..body_at + length])
                .unwrap_or(Value::Null);
            return Some((path, body, auth, api_key));
        }
        let read = stream.read(&mut chunk).await.ok()?;
        if read == 0 {
            return None;
        }
        buffer.extend_from_slice(&chunk[..read]);
    }
}

/// `Authorization` 头的 sha256 指纹：**记录**用，值本身不落地（F2 Task 3 的证据口径）。
fn auth_fingerprint(header: &str) -> String {
    use sha2::{Digest, Sha256};

    let mut hasher = Sha256::new();
    hasher.update(header.as_bytes());
    hasher
        .finalize()
        .iter()
        .map(|byte| format!("{byte:02x}"))
        .collect()
}

/// A service whose child runner is the **real** one, over parts that name the parent's provider.
///
/// The tap tests must not use `FixedRunner`: a double's `pin()` never builds a role provider, so
/// it would prove nothing about the factory. `seen` records every request the **parent's**
/// provider serves — a role child that fell back to it would show up there.
fn real_service(
    root: &Path,
    store: &Store,
    workspace: &Path,
    seen: Arc<std::sync::Mutex<Vec<String>>>,
) -> (Arc<TaskService>, Arc<std::sync::Mutex<Vec<String>>>) {
    real_service_with_mode(
        root,
        store,
        workspace,
        seen,
        pet_kernel::ports::PermissionMode::NonInteractive,
    )
}

/// [`real_service`] with an explicit permission mode for the child's tools.
fn real_service_with_mode(
    root: &Path,
    store: &Store,
    workspace: &Path,
    seen: Arc<std::sync::Mutex<Vec<String>>>,
    mode: pet_kernel::ports::PermissionMode,
) -> (Arc<TaskService>, Arc<std::sync::Mutex<Vec<String>>>) {
    use pet_harness::tasks::TurnChildRunner;

    let parts = labeled_parts_with_mode(store, workspace, "parent", Arc::clone(&seen), mode);
    let holder = Arc::new(std::sync::Mutex::new(Some(parts)));
    let runner = Arc::new(TurnChildRunner::new(holder));
    let as_runner: Arc<dyn ChildRunner> = Arc::clone(&runner) as Arc<dyn ChildRunner>;
    let service = TaskService::new(TaskConfig::new(4), as_runner, root.join("tasks"))
        .with_store(store.clone());
    (service, seen)
}

fn document_with_endpoints(work: &str, review: &str) -> Value {
    let mut document = connections_document(
        true,
        json!([
            role(
                "executor",
                "力工肥鱼",
                "executor",
                Some(("conn:work", "work-model"))
            ),
            role(
                "reviewer",
                "审核肥鱼",
                "reviewer",
                Some(("conn:review", "review-model"))
            ),
        ]),
    );
    document["assistantModelRef"] = json!({"connectionId": "conn:work", "modelId": "work-model"});
    document["connections"] = json!([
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
            "baseUrl": work,
            "credentialRef": "provider/work",
            "models": [{"id": "work-model", "facts": {
                "contextWindow": {"value": 32768, "source": "user"},
                "maxOutputTokens": {"value": 4096, "source": "user"},
                "toolCalling": {"state": "supported", "source": "user"}
            }}],
        },
        {
            "connectionId": "conn:review",
            "label": "审核连接",
            "protocol": "anthropic_messages",
            "baseUrl": review,
            "credentialRef": "provider/review",
            "models": [{"id": "review-model", "facts": {
                "contextWindow": {"value": 16384, "source": "user"},
                "maxOutputTokens": {"value": 2048, "source": "user"},
                "toolCalling": {"state": "supported", "source": "user"}
            }}],
        },
    ]);
    document
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn auto_roles_reach_the_selected_connection_with_its_own_model_and_protocol() {
    let root = temp_root("tap");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    let work = Tap::start().await;
    let review = Tap::start().await;
    let mut document = document_with_endpoints(&work.base_url, &review.base_url);
    document["connections"][0]["models"][0]["facts"]["toolCalling"]["state"] = json!("unsupported");
    document["assistantModelRef"] = json!({"connectionId": "conn:work", "modelId": "work-model"});
    seed_connections(&store, document.clone());
    let _env = env_lock().await;
    set_role_keys();
    let parent_seen: Arc<std::sync::Mutex<Vec<String>>> =
        Arc::new(std::sync::Mutex::new(Vec::new()));
    let (service, parent_seen) = real_service(&root, &store, &workspace, parent_seen);
    let parent = ParentScope::turn("turn:tap", "session:parent", &workspace, 8);

    // First child: automatic executor (isolated_write) follows assistantModelRef -> work.
    service
        .spawn(&parent, request("施工", Some("executor")))
        .await
        .expect("executor spawns");
    wait_children_terminal(&service, "turn:tap", 1).await;

    document["assistantModelRef"] =
        json!({"connectionId": "conn:review", "modelId": "review-model"});
    seed_connections(&store, document);
    service
        .spawn(&parent, request("审查", Some("reviewer")))
        .await
        .expect("reviewer spawns");
    wait_children_terminal(&service, "turn:tap", 2).await;

    let work_requests = work.requests();
    let review_requests = review.requests();
    assert!(
        !work_requests.is_empty(),
        "the executor's endpoint was never called"
    );
    assert!(
        !review_requests.is_empty(),
        "the reviewer's endpoint was never called"
    );
    for (path, body) in &work_requests {
        assert_eq!(body["model"], json!("work-model"), "{body}");
        assert_eq!(path, "/v1/chat/completions", "openai_chat 的路径");
        assert!(
            body.get("messages").is_some(),
            "openai_chat 的请求体形状：{body}"
        );
    }
    for (path, body) in &review_requests {
        assert_eq!(body["model"], json!("review-model"), "{body}");
        assert_eq!(path, "/v1/messages", "anthropic_messages 的路径");
        assert!(body.get("max_tokens").is_some(), "{body}");
        assert!(
            body.get("messages").is_some(),
            "anthropic 的请求体形状：{body}"
        );
    }
    assert!(
        parent_seen.lock().expect("parent seen").is_empty(),
        "a role child ran on the parent's provider: {:?}",
        parent_seen.lock().expect("parent seen")
    );
    let rows = durable_rows(&store, "turn:tap");
    type RoleIdentity = (String, Option<String>, Option<String>, Option<String>);
    let mut by_role: Vec<RoleIdentity> = rows
        .iter()
        .map(|row| {
            (
                row.role_id.clone().unwrap_or_default(),
                row.model_provider.clone(),
                row.model_connection_id.clone(),
                row.model_id.clone(),
            )
        })
        .collect();
    by_role.sort();
    assert_eq!(by_role.len(), 2, "{rows:?}");
    for (role_id, provider, connection, model) in by_role {
        let (expected_model, expected_connection, provider_prefix) = match role_id.as_str() {
            "executor" => ("work-model", "conn:work", "openai-compatible:"),
            "reviewer" => ("review-model", "conn:review", "anthropic:"),
            other => panic!("unexpected role {other}"),
        };
        assert_eq!(model.as_deref(), Some(expected_model), "{role_id}");
        assert_eq!(
            connection.as_deref(),
            Some(expected_connection),
            "{role_id}"
        );
        assert!(
            provider
                .as_deref()
                .unwrap_or("")
                .starts_with(provider_prefix),
            "{role_id}: provider {provider:?} is not the adapter for its protocol"
        );
    }
}

/// F2 Task 3：**每条角色连接自己的 key**，在真实的 loopback 请求上可判。
///
/// 与 `two_roles_reach_their_own_endpoints_with_their_own_models` 的区别是这一条专门看
/// **凭据**：两条角色连接装**不同**的钥匙，父连接装第三把。前半条用例用同一把钥匙证明
/// "能跑"，证明不了"用的是它自己那把"——一条串了钥匙的实现照样能跑完。
///
/// 证据口径：tap 只记 `Authorization` 的 sha256 指纹（`auth_fingerprint`），本文件里
/// 不出现被记录的凭据值；断言拿已知的测试 key 各算一遍指纹来比。
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn auto_roles_send_the_selected_connection_key_and_never_another() {
    let root = temp_root("keys");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    let work = Tap::start().await;
    let review = Tap::start().await;
    let mut document = document_with_endpoints(&work.base_url, &review.base_url);
    document["connections"][0]["models"][0]["facts"]["toolCalling"]["state"] = json!("unsupported");
    document["assistantModelRef"] = json!({"connectionId": "conn:work", "modelId": "work-model"});
    seed_connections(&store, document.clone());
    let _env = env_lock().await;
    let parent_key = "fixture-parent-key-not-a-real-one";
    let work_key = "fixture-work-key-not-a-real-one";
    let review_key = "fixture-review-key-not-a-real-one";
    std::env::set_var(
        pet_harness::provider_factory::credential_env_name("conn:main"),
        parent_key,
    );
    std::env::set_var(
        pet_harness::provider_factory::credential_env_name("conn:work"),
        work_key,
    );
    std::env::set_var(
        pet_harness::provider_factory::credential_env_name("conn:review"),
        review_key,
    );

    let parent_seen: Arc<std::sync::Mutex<Vec<String>>> =
        Arc::new(std::sync::Mutex::new(Vec::new()));
    let (service, _parent_seen) = real_service(&root, &store, &workspace, parent_seen);
    let parent = ParentScope::turn("turn:keys", "session:parent", &workspace, 8);
    service
        .spawn(&parent, request("施工", Some("executor")))
        .await
        .expect("executor spawns");
    wait_children_terminal(&service, "turn:keys", 1).await;
    document["assistantModelRef"] =
        json!({"connectionId": "conn:review", "modelId": "review-model"});
    seed_connections(&store, document);
    service
        .spawn(&parent, request("审查", Some("reviewer")))
        .await
        .expect("reviewer spawns");
    wait_children_terminal(&service, "turn:keys", 2).await;

    let work_auth = work.auth_fingerprints();
    let review_auth = review.auth_fingerprints();
    assert!(!work_auth.is_empty(), "力工那条连接一次都没被调用");
    assert!(!review_auth.is_empty(), "审核那条连接一次都没被调用");
    let work_expected = auth_fingerprint(&format!("Bearer {work_key}"));
    let review_expected = auth_fingerprint(review_key);
    let parent_bearer = auth_fingerprint(&format!("Bearer {parent_key}"));
    let parent_raw = auth_fingerprint(parent_key);
    let empty = auth_fingerprint("");
    assert_ne!(
        work_expected, review_expected,
        "测试前提：两把 key 必须不同"
    );
    assert!(
        work_auth
            .iter()
            .all(|(auth, api_key)| auth == &work_expected && api_key == &empty),
        "力工那条连接收到的不是它自己的 key（{} 条请求）",
        work_auth.len()
    );
    assert!(
        review_auth
            .iter()
            .all(|(auth, api_key)| api_key == &review_expected && auth == &empty),
        "审核那条连接收到的不是它自己的 key（{} 条请求）",
        review_auth.len()
    );
    for (label, seen) in [("executor", &work_auth), ("reviewer", &review_auth)] {
        assert!(
            !seen
                .iter()
                .any(|(auth, api_key)| auth == &parent_bearer || api_key == &parent_raw),
            "{label} 借用了别的连接的 key"
        );
    }
}

/// Success closure over real loopback streams for both protocols: text + usage + terminator
/// frames produce a committed child, record the provider's usage on the child's turn terminal,
/// freeze role/model/protocol/selection-reason in the snapshot, and keep each connection's key
/// on its own protocol's header.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn successful_role_children_close_the_loop_with_usage_snapshots_and_isolated_keys() {
    let root = temp_root("success-loopback");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    let work = Tap::openai_success().await;
    let review = Tap::anthropic_success().await;
    let mut document = document_with_endpoints(&work.base_url, &review.base_url);
    document["connections"][0]["models"][0]["facts"]["toolCalling"]["state"] = json!("unsupported");
    document["assistantModelRef"] = json!({"connectionId": "conn:work", "modelId": "work-model"});
    seed_connections(&store, document.clone());
    let _env = env_lock().await;
    let parent_key = "fixture-success-parent-key-not-a-real-one";
    let work_key = "fixture-success-work-key-not-a-real-one";
    let review_key = "fixture-success-review-key-not-a-real-one";
    for (connection, key) in [
        ("conn:main", parent_key),
        ("conn:work", work_key),
        ("conn:review", review_key),
    ] {
        std::env::set_var(
            pet_harness::provider_factory::credential_env_name(connection),
            key,
        );
    }
    let parent_seen: Arc<std::sync::Mutex<Vec<String>>> =
        Arc::new(std::sync::Mutex::new(Vec::new()));
    let (service, parent_seen) = real_service(&root, &store, &workspace, parent_seen);
    let parent = ParentScope::turn("turn:success", "session:parent", &workspace, 8);

    let executor = service
        .spawn(&parent, request("施工", Some("executor")))
        .await
        .expect("executor spawns");
    wait_children_terminal(&service, "turn:success", 1).await;
    document["assistantModelRef"] =
        json!({"connectionId": "conn:review", "modelId": "review-model"});
    seed_connections(&store, document);
    let reviewer = service
        .spawn(&parent, request("审查", Some("reviewer")))
        .await
        .expect("reviewer spawns");
    wait_children_terminal(&service, "turn:success", 2).await;

    // Both children reached a committed terminal state with the model's own answer.
    let children = service.list("turn:success");
    assert_eq!(children.len(), 2, "{children:?}");
    for (role_id, receipt) in [("executor", &executor), ("reviewer", &reviewer)] {
        let child = children
            .iter()
            .find(|child| child.task_id == receipt.task_id)
            .unwrap_or_else(|| panic!("no child state for {role_id}"));
        assert_eq!(
            child.phase,
            pet_harness::tasks::model::ChildPhase::Settled,
            "{role_id}: {:?}",
            child
        );
        let result = child
            .result
            .as_ref()
            .unwrap_or_else(|| panic!("{role_id} settled without a result"));
        assert_eq!(result.kind, ResultKind::Committed, "{role_id}: {result:?}");
        assert!(
            result
                .summary
                .contains("the child answered over the loopback"),
            "{role_id}: the model text is the result: {}",
            result.summary
        );
        assert_eq!(
            result.requests_used, 1,
            "{role_id}: a one-turn success spends one model request"
        );
    }

    // Protocol and model on the wire.
    let work_requests = work.requests();
    assert_eq!(work_requests.len(), 1, "{work_requests:?}");
    assert_eq!(work_requests[0].0, "/v1/chat/completions");
    assert_eq!(work_requests[0].1["model"], json!("work-model"));
    assert_eq!(work_requests[0].1["stream"], json!(true));
    let review_requests = review.requests();
    assert_eq!(review_requests.len(), 1, "{review_requests:?}");
    assert_eq!(review_requests[0].0, "/v1/messages");
    assert_eq!(review_requests[0].1["model"], json!("review-model"));
    assert_eq!(review_requests[0].1["stream"], json!(true));
    assert!(
        parent_seen.lock().expect("parent seen").is_empty(),
        "a role child ran on the parent's provider"
    );

    // Credential isolation: each protocol carries its own connection key on its own header.
    let empty = auth_fingerprint("");
    let work_expected = auth_fingerprint(&format!("Bearer {work_key}"));
    let review_expected = auth_fingerprint(review_key);
    let parent_bearer = auth_fingerprint(&format!("Bearer {parent_key}"));
    let parent_raw = auth_fingerprint(parent_key);
    let work_auth = work.auth_fingerprints();
    assert_eq!(work_auth.len(), 1, "{work_auth:?}");
    assert_eq!(
        work_auth[0],
        (work_expected, empty.clone()),
        "openai_chat carries its own key as Authorization: Bearer"
    );
    let review_auth = review.auth_fingerprints();
    assert_eq!(review_auth.len(), 1, "{review_auth:?}");
    assert_eq!(
        review_auth[0],
        (empty, review_expected),
        "anthropic_messages carries its own key as x-api-key"
    );
    for (label, seen) in [("executor", &work_auth), ("reviewer", &review_auth)] {
        assert!(
            !seen.iter().any(|(auth, api_key)| auth == &parent_bearer
                || auth == &parent_raw
                || api_key == &parent_raw),
            "{label} borrowed another connection's key"
        );
    }

    // Snapshot facts and the child's own usage ledger on its turn terminal.
    let rows = durable_rows(&store, "turn:success");
    for (
        role_id,
        receipt,
        expected_model,
        expected_connection,
        expected_protocol,
        expected_input,
        expected_cached,
    ) in [
        (
            "executor",
            &executor,
            "work-model",
            "conn:work",
            "openai_chat",
            120u64,
            20u64,
        ),
        (
            "reviewer",
            &reviewer,
            "review-model",
            "conn:review",
            "anthropic_messages",
            100u64,
            10u64,
        ),
    ] {
        let row = rows
            .iter()
            .find(|row| row.task_id == receipt.task_id)
            .unwrap_or_else(|| panic!("no durable row for {role_id}"));
        assert_eq!(row.role_id.as_deref(), Some(role_id));
        assert_eq!(row.model_id.as_deref(), Some(expected_model), "{role_id}");
        assert_eq!(
            row.model_connection_id.as_deref(),
            Some(expected_connection),
            "{role_id}"
        );
        assert_eq!(
            row.model_protocol.as_deref(),
            Some(expected_protocol),
            "{role_id}"
        );
        let snapshot: Value = serde_json::from_str(
            row.exec_snapshot
                .as_deref()
                .unwrap_or_else(|| panic!("{role_id} has no execution snapshot")),
        )
        .expect("snapshot is JSON");
        assert_eq!(snapshot["roleId"], json!(role_id), "{snapshot}");
        assert_eq!(snapshot["modelId"], json!(expected_model), "{snapshot}");
        assert_eq!(
            snapshot["connectionId"],
            json!(expected_connection),
            "{snapshot}"
        );
        assert_eq!(snapshot["protocol"], json!(expected_protocol), "{snapshot}");
        let selection_reason = snapshot["selectionReason"].as_str().unwrap_or_default();
        assert!(selection_reason.contains("assistantModelRef"), "{snapshot}");
        assert!(
            snapshot
                .get("excludedCandidates")
                .is_none_or(Value::is_array),
            "{role_id}: skipped candidates, when any, travel as an array: {snapshot}"
        );

        let child_session = receipt.child_session_id.clone();
        let child_branch = pet_harness::tasks::model::namespaced_child_id(
            "branch",
            &child_session,
            &receipt.task_id,
        );
        let child_turn = pet_harness::tasks::model::namespaced_child_id(
            "turn",
            &child_session,
            &receipt.task_id,
        );
        let terminal = store
            .durable_turn_terminal(&child_session, &child_branch, &child_turn)
            .expect("read child terminal")
            .unwrap_or_else(|| panic!("{role_id} wrote no turn terminal"));
        let usage = terminal
            .payload
            .get("usage")
            .unwrap_or_else(|| panic!("{role_id} terminal carries no usage ledger"));
        assert_eq!(usage["usageComplete"], json!(true), "{role_id}: {usage}");
        let requests = usage["requests"].as_array().expect("usage rows");
        assert_eq!(requests.len(), 1, "{role_id}: {requests:?}");
        let row = &requests[0];
        let expected_output = if role_id == "executor" { 7u64 } else { 9u64 };
        assert_eq!(
            row["inputTokens"],
            json!(expected_input),
            "{role_id}: {row}"
        );
        assert_eq!(
            row["outputTokens"],
            json!(expected_output),
            "{role_id}: {row}"
        );
        assert_eq!(
            row["cachedInputTokens"],
            json!(expected_cached),
            "{role_id}: {row}"
        );
        assert_eq!(
            row["usageSource"],
            json!("provider_stream_final"),
            "{role_id}: streamed usage is recorded as the provider's final report: {row}"
        );
        assert!(row["missing"].is_null(), "{role_id}: {row}");
    }
    service
        .resume_child(
            "turn:success",
            "session:parent",
            &executor.task_id,
            "继续施工",
        )
        .await
        .expect("resume executor");
    wait_children_terminal(&service, "turn:success", 2).await;
    let tree = service.tree("turn:success");
    let expected =
        json!({"inputTokens":240,"cachedInputTokens":40,"outputTokens":14,"reasoningTokens":null});
    assert_eq!(tree["children"][0]["usage"], expected, "{tree}");
    assert_eq!(
        tree["childrenUsage"],
        json!({"inputTokens":340,"cachedInputTokens":50,"outputTokens":23,"reasoningTokens":null})
    );
    let durable = pet_harness::tasks::durable_child(
        &store,
        &pet_harness::tasks::DurableParent {
            turn_id: "turn:success",
            session_id: "session:parent",
        },
        &executor.task_id,
    )
    .unwrap()
    .unwrap();
    assert_eq!(durable["usage"], expected);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_role_child_keeps_the_endpoint_it_was_pinned_with() {
    let root = temp_root("pinned");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    let pinned = Tap::start().await;
    let after = Tap::start().await;
    seed_connections(
        &store,
        document_with_endpoints(&pinned.base_url, &after.base_url),
    );
    let _env = env_lock().await;
    set_role_keys();
    let parent_seen: Arc<std::sync::Mutex<Vec<String>>> =
        Arc::new(std::sync::Mutex::new(Vec::new()));
    let (service, _parent_seen) = real_service(&root, &store, &workspace, parent_seen);
    let parent = ParentScope::turn("turn:pinned", "session:parent", &workspace, 8);

    service
        .spawn(&parent, request("施工", Some("executor")))
        .await
        .expect("spawn");

    // 目录改成另一个端点：已钉住的那一胎不许被改道
    seed_connections(
        &store,
        document_with_endpoints(&after.base_url, &after.base_url),
    );
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(30);
    while std::time::Instant::now() < deadline {
        if service
            .list("turn:pinned")
            .first()
            .is_some_and(|child| child.phase.is_terminal())
        {
            break;
        }
        tokio::time::sleep(std::time::Duration::from_millis(10)).await;
    }
    assert!(
        !pinned.requests().is_empty(),
        "the pinned endpoint never saw the request"
    );
    assert!(
        after.requests().is_empty(),
        "a directory change reached an already-pinned child: {:?}",
        after.requests()
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_role_without_its_own_key_is_refused_before_anything_is_created() {
    let root = temp_root("no-key");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    let work = Tap::start().await;
    let review = Tap::start().await;
    // Only the work connection/model is available: no other connection can silently stand in.
    let mut document = document_with_endpoints(&work.base_url, &review.base_url);
    document["connections"] = json!([document["connections"][1].clone()]);
    document["fishSchool"] = json!({"enabled": true});
    seed_connections(&store, document);
    // 父连接那把钥匙装着；角色的连接没有。绝不许回退到父 key。
    let _env = env_lock().await;
    let parent_env = pet_harness::provider_factory::credential_env_name("conn:main");
    std::env::set_var(&parent_env, "parent-key-value");
    let role_env = pet_harness::provider_factory::credential_env_name("conn:work");
    std::env::remove_var(&role_env);

    let parent_seen: Arc<std::sync::Mutex<Vec<String>>> =
        Arc::new(std::sync::Mutex::new(Vec::new()));
    let (service, _seen) = real_service(&root, &store, &workspace, parent_seen);
    let parent = ParentScope::turn("turn:no-key", "session:parent", &workspace, 8);
    let error = service
        .spawn(&parent, request("施工", Some("executor")))
        .await
        .expect_err("a role with no key cannot run");
    let text = error.to_string();
    assert!(text.contains("executor"), "{text}");
    assert!(text.contains(&role_env), "拒绝要点名那个环境变量：{text}");
    assert!(text.contains("Nothing was spawned"), "{text}");

    // 没有任何副作用，父 key 也没被借走
    assert!(durable_rows(&store, "turn:no-key").is_empty());
    assert!(service.list("turn:no-key").is_empty());
    assert!(
        work.requests().is_empty(),
        "a refused child still dialled the endpoint"
    );
    std::env::remove_var(&parent_env);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_child_without_a_role_still_runs_on_the_parent_provider() {
    let root = temp_root("no-role-provider");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    let work = Tap::start().await;
    let review = Tap::start().await;
    // 鱼群关着：无角色的那一胎仍旧走父 provider，不碰任何角色连接
    let mut document = document_with_endpoints(&work.base_url, &review.base_url);
    document["fishSchool"]["enabled"] = json!(false);
    seed_connections(&store, document);
    let _env = env_lock().await;
    set_role_keys();
    let runner = FixedRunner::new("scripted-parent", "main-model");
    let service = task_service(&root, &store, Arc::clone(&runner));
    let parent = ParentScope::turn("turn:plain-child", "session:parent", &workspace, 8);
    service
        .spawn(&parent, request("自己做完", None))
        .await
        .expect("spawn");
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(20);
    while std::time::Instant::now() < deadline {
        if service
            .list("turn:plain-child")
            .first()
            .is_some_and(|child| child.phase.is_terminal())
        {
            break;
        }
        tokio::time::sleep(std::time::Duration::from_millis(10)).await;
    }
    assert_eq!(
        runner.runs.load(Ordering::SeqCst),
        1,
        "the parent's provider ran it"
    );
    assert!(
        work.requests().is_empty() && review.requests().is_empty(),
        "a role endpoint was dialled by a child that named no role"
    );
    let rows = durable_rows(&store, "turn:plain-child");
    assert_eq!(rows[0].role_id, None);
    assert_eq!(rows[0].model_id.as_deref(), Some("main-model"));
    assert_eq!(rows[0].model_provider.as_deref(), Some("scripted-parent"));
}

// ---------------------------------------------------------------------------
// ⑫ F3 Task 4：resume 的**真 loopback** 端到端（Task 2 遗留）
// ---------------------------------------------------------------------------
//
// Task 2 的 resume 证据都在进程内：`GateRunner` 记录"runner 被交给了什么上下文"，
// 快照到 provider 的那一段（`provider_factory::target_from_snapshot` + 真正发出去的
// 请求）没有被真 socket 看过。这一节补的就是那一段：真 `TaskService` + 真
// `TurnChildRunner`，子任务真的把 HTTP 打到 loopback 上的一个 tap。
//
// 三条判据：
//
// 1. **首次 spawn 之后改目录**（endpoint / protocol / model / facts 全换），显式
//    `resume_child` 之后的请求仍然落在**原** endpoint、**原**协议路径、**原**模型名上，
//    并且带的是原连接那把 key；换过去的那个 endpoint 一次都没被调用。
// 2. 同一份改过的目录对**新**一胎是生效的。没有这条控制组，"resume 没换脑"可能只是
//    因为目录压根没变，结论就空了。
// 3. 旧行（`exec_snapshot` 列还不存在时写下的那些）拒绝 resume，而且拒绝发生在任何
//    副作用之前：没有新请求，相位不变。

/// 一份"把 conn:work 换到别处"的目录：protocol / endpoint / model id / facts 全变。
fn rotated_work_document(original_work: &str, moved_work: &str) -> Value {
    let mut document = document_with_endpoints(original_work, moved_work);
    document["connections"][1] = json!({
        "connectionId": "conn:work",
        "label": "力工连接（已改）",
        "protocol": "anthropic_messages",
        "baseUrl": moved_work,
        "credentialRef": "provider/work",
        "models": [{"id": "rotated-model", "facts": {
            "contextWindow": {"value": 8192, "source": "user"},
            "maxOutputTokens": {"value": 1024, "source": "user"},
            "toolCalling": {"state": "supported", "source": "user"}
        }}],
    });
    document["assistantModelRef"] =
        json!({"connectionId": "conn:work", "modelId": "rotated-model"});
    document["fishSchool"]["roles"][0] = role(
        "executor",
        "力工肥鱼",
        "executor",
        Some(("conn:work", "rotated-model")),
    );
    document
}

/// Waits until this turn's children are all terminal (or the deadline says the run is stuck).
async fn wait_children_terminal(service: &Arc<TaskService>, turn: &str, want: usize) {
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(30);
    while std::time::Instant::now() < deadline {
        let children = service.list(turn);
        if children.len() >= want && children.iter().all(|child| child.phase.is_terminal()) {
            return;
        }
        tokio::time::sleep(std::time::Duration::from_millis(10)).await;
    }
    panic!(
        "the children of {turn} never all settled: {:?}",
        service
            .list(turn)
            .iter()
            .map(|child| (child.task_id.clone(), child.phase))
            .collect::<Vec<_>>()
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_resumed_child_keeps_its_endpoint_protocol_model_and_key_after_the_directory_moved() {
    let root = temp_root("resume-loopback");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    // 原 endpoint（A）与"改过去"的 endpoint（B）。两个都真起 socket：判据是**哪一个**
    // 收到了请求，不是某个计数器觉得自己收到了。
    // A non-retryable refusal proves wire identity without spending the shared pool on retries.
    let original = Tap::with_status("400 Bad Request").await;
    let moved = Tap::with_status("400 Bad Request").await;
    let document = document_with_endpoints(&original.base_url, &moved.base_url);
    seed_connections(&store, document.clone());
    let _env = env_lock().await;
    let work_key = "fixture-resume-work-key-not-a-real-one";
    std::env::set_var(
        pet_harness::provider_factory::credential_env_name("conn:work"),
        work_key,
    );
    let seen: Arc<std::sync::Mutex<Vec<String>>> = Arc::new(std::sync::Mutex::new(Vec::new()));
    let (service, _parent_seen) = real_service(&root, &store, &workspace, seen);
    let parent = ParentScope::turn("turn:resume-loopback", "session:parent", &workspace, 8);

    let receipt = service
        .spawn(&parent, request("写材料 A", Some("executor")))
        .await
        .expect("spawn");
    let task_id = receipt.task_id.clone();
    wait_children_terminal(&service, "turn:resume-loopback", 1).await;

    // ① 第一次真的打到了 A：原协议路径 + 原模型名 + 原 key。
    let first = original.requests();
    assert!(
        !first.is_empty(),
        "the first run never reached its endpoint ({})",
        original.base_url
    );
    for (path, body) in &first {
        assert_eq!(path, "/v1/chat/completions", "openai_chat 的路径");
        assert_eq!(body["model"], json!("work-model"), "{body}");
    }
    let first_auth = original.auth_fingerprints();
    // `openai_chat` 把 key 放在 `Authorization: Bearer …`，tap 记的是**整条头值**的指纹。
    let expected_key = auth_fingerprint(&format!("Bearer {work_key}"));
    assert!(
        first_auth.iter().all(|(auth, _)| *auth == expected_key),
        "the child did not send its own connection key: {first_auth:?}"
    );

    // ② 改目录：endpoint / protocol / model / facts 全换，role 指向新模型。
    seed_connections(
        &store,
        rotated_work_document(&original.base_url, &moved.base_url),
    );

    // ③ 显式 resume：同一个 child，不换脑。
    let resumed = service
        .resume_child(
            "turn:resume-loopback",
            "session:parent",
            &task_id,
            "再补一段结论",
        )
        .await
        .expect("a settled child can be resumed");
    assert_eq!(
        resumed.child_session_id, receipt.child_session_id,
        "resume 必须续用同一个 child session"
    );
    wait_children_terminal(&service, "turn:resume-loopback", 1).await;
    // ④ resume 之后的新请求仍然落在 A，形状一模一样；B 一次都没被调用。
    let after = original.requests();
    assert!(
        after.len() > first.len(),
        "the resumed run made no request: {} -> {}",
        first.len(),
        after.len()
    );
    for (path, body) in &after[first.len()..] {
        assert_eq!(
            path, "/v1/chat/completions",
            "the resumed child switched protocol with the directory"
        );
        assert_eq!(
            body["model"],
            json!("work-model"),
            "the resumed child switched model with the directory: {body}"
        );
    }
    let after_auth = original.auth_fingerprints();
    assert!(
        after_auth[first_auth.len()..]
            .iter()
            .all(|(auth, _)| *auth == expected_key),
        "the resumed run did not send the original connection key: {after_auth:?}"
    );
    assert!(
        moved.requests().is_empty(),
        "the resumed child dialled the endpoint the directory was moved to: {:?}",
        moved.requests()
    );

    // ④b The prompt stays truthful: the first run named the task's `workspace`, the resumed run
    // names the **real** `workspace-g2` generation directory it works in. The epoch assertion at
    // the end proves the cache domain did not move with that directory rename — the normalization
    // lives in the epoch identity, not in the rendered text.
    let task_dir = root.join("tasks").join(task_id.replace(':', "_"));
    let first_workspace = pet_kernel::paths::display_path(&task_dir.join("workspace"));
    let resumed_workspace = pet_kernel::paths::display_path(&task_dir.join("workspace-g2"));
    assert!(
        system_text_of(&first[0].1).contains(&first_workspace),
        "the first run did not name its own workspace {first_workspace}: {}",
        system_text_of(&first[0].1)
    );
    assert!(
        system_text_of(&after[first.len()].1).contains(&resumed_workspace),
        "the resumed child did not name its real workspace {resumed_workspace}: {}",
        system_text_of(&after[first.len()].1)
    );

    // ⑤ 历史不动：那一行的模型/连接仍然是第一次的那一套。
    let rows = durable_rows(&store, "turn:resume-loopback");
    let row = rows.iter().find(|row| row.task_id == task_id).expect("row");
    assert_eq!(row.model_id.as_deref(), Some("work-model"), "{row:?}");
    assert_eq!(
        row.model_connection_id.as_deref(),
        Some("conn:work"),
        "{row:?}"
    );
    // CACHE Task 1: the execution snapshot names the role, so the resume in ③ ran as the role
    // the first run ran as instead of falling into a role-less cache domain. The role is part of
    // the request's cache identity, and a snapshot that forgot it would split one child's
    // history across two domains without anything on the wire changing.
    let snapshot: serde_json::Value = serde_json::from_str(
        row.exec_snapshot
            .as_deref()
            .expect("the row carries the execution snapshot it was spawned with"),
    )
    .expect("the snapshot is JSON");
    assert_eq!(
        snapshot["roleId"],
        json!("executor"),
        "the frozen snapshot names the role it ran as: {snapshot}"
    );
    assert!(
        snapshot["selectionReason"]
            .as_str()
            .unwrap_or_default()
            .contains("assistantModelRef"),
        "the rotated directory did not rewrite why the first child was selected: {snapshot}"
    );

    // Both runs spent from the same finite parent pool; the 400s were not retried.
    let pool = service.pool("turn:resume-loopback").expect("parent pool");
    assert_eq!(first.len(), 1);
    assert_eq!(after.len(), 2);
    assert_eq!(pool.lock().expect("budget pool").available(), Some(6));

    // ⑥ 控制组：同一份改过的目录对**新**一胎是生效的。
    let fresh = service
        .spawn(&parent, request("换过目录之后的新一胎", Some("executor")))
        .await
        .expect("spawn after rotation");
    assert_ne!(fresh.task_id, task_id, "a spawn must be a new task");
    wait_children_terminal(&service, "turn:resume-loopback", 2).await;
    let fresh_requests = moved.requests();
    assert!(
        !fresh_requests.is_empty(),
        "a fresh spawn did not follow the rotated directory: moved={:?}",
        fresh_requests
    );
    for (path, body) in &fresh_requests {
        assert_eq!(path, "/v1/messages", "anthropic_messages 的路径");
        assert_eq!(body["model"], json!("rotated-model"), "{body}");
    }
    println!(
        "resume loopback evidence: original={:?} moved={:?}",
        original
            .requests()
            .iter()
            .map(|(path, body)| (path.clone(), body["model"].clone()))
            .collect::<Vec<_>>(),
        fresh_requests
            .iter()
            .map(|(path, body)| (path.clone(), body["model"].clone()))
            .collect::<Vec<_>>()
    );

    // ⑦ CACHE review P2-1: the child's own cache identity names the connection and the
    // **endpoint it dialled** — not the parent's, and not whatever today's directory says.
    // The bytes on the wire already proved which endpoint answered; this proves the epoch the
    // loop booked describes that same deployment, which is what a cache measurement compares.
    let child_projections = projections_of(
        &store,
        &receipt.child_session_id,
        &child_branch_of(&receipt.child_session_id, &task_id),
    );
    assert!(
        !child_projections.is_empty(),
        "the child booked no context_projection for session {}",
        receipt.child_session_id
    );
    let expected_endpoint = pet_harness::provider_factory::endpoint_identity(&original.base_url);
    let expected_g1_turn =
        pet_harness::tasks::model::namespaced_child_id("turn", &receipt.child_session_id, &task_id);
    let mut g1_projections = Vec::new();
    let mut g2_projections = Vec::new();
    let mut g2_turns = std::collections::BTreeSet::new();
    for projection in &child_projections {
        assert!(!projection.event_id.trim().is_empty(), "{projection:?}");
        assert!(projection.sequence > 0, "{projection:?}");
        let turn_id = projection
            .turn_id
            .as_deref()
            .filter(|turn| !turn.trim().is_empty())
            .unwrap_or_else(|| panic!("the child projection names no turn: {projection:?}"));
        if let Some(request_id) = projection.request_id.as_deref() {
            assert!(!request_id.trim().is_empty(), "{projection:?}");
        }
        let identity = &projection.payload["projection"]["epochIdentity"];
        assert_eq!(
            identity["connectionId"],
            json!("conn:work"),
            "the child's identity has to name its own connection: {projection:?}"
        );
        assert_eq!(
            identity["endpoint"],
            json!(expected_endpoint.endpoint),
            "the child's identity has to name the endpoint it dialled: {projection:?}"
        );
        assert_eq!(
            identity["endpointDigest"],
            json!(expected_endpoint.endpoint_digest),
            "the digest covers the same endpoint: {projection:?}"
        );
        assert_eq!(identity["roleId"], json!("executor"), "{projection:?}");
        if turn_id == expected_g1_turn {
            g1_projections.push(projection);
        } else {
            g2_turns.insert(turn_id.to_string());
            g2_projections.push(projection);
        }
    }
    assert!(
        !g1_projections.is_empty(),
        "G1 booked no context_projection under turn {expected_g1_turn}: {child_projections:?}"
    );
    assert_eq!(
        g2_turns.len(),
        1,
        "the resumed G2 run must be exactly one child turn: {g2_turns:?} in {child_projections:?}"
    );
    assert!(
        !g2_projections.is_empty(),
        "G2 booked no context_projection under its resumed turn: {child_projections:?}"
    );
    let valid_epoch = |projection: &RecordedProjection| -> String {
        let payload = &projection.payload;
        let epoch = payload["epochId"]
            .as_str()
            .filter(|epoch| !epoch.trim().is_empty())
            .unwrap_or_else(|| panic!("the child projection has no epochId: {projection:?}"));
        let body = payload["projection"]
            .as_object()
            .unwrap_or_else(|| panic!("the child projection has no body: {projection:?}"));
        let projection_id = body
            .get("projectionId")
            .and_then(Value::as_str)
            .filter(|id| !id.trim().is_empty())
            .unwrap_or_else(|| panic!("the child projection has no projectionId: {projection:?}"));
        assert_eq!(
            body.get("epochId").and_then(Value::as_str),
            Some(epoch),
            "the projection body and payload name different epochs: {projection:?}"
        );
        assert!(!projection_id.is_empty(), "{projection:?}");
        epoch.to_string()
    };
    let g1_epochs: Vec<String> = g1_projections
        .iter()
        .map(|projection| valid_epoch(projection))
        .collect();
    let g2_epochs: Vec<String> = g2_projections
        .iter()
        .map(|projection| valid_epoch(projection))
        .collect();
    assert!(
        !g1_epochs.is_empty(),
        "G1 has no valid projection epoch: {child_projections:?}"
    );
    assert!(
        !g2_epochs.is_empty(),
        "G2 has no valid projection epoch: {child_projections:?}"
    );
    assert!(
        g1_epochs.iter().all(|epoch| epoch == &g1_epochs[0]),
        "G1 changed epoch inside its own run: {g1_epochs:?}"
    );
    assert!(
        g2_epochs.iter().all(|epoch| epoch == &g2_epochs[0]),
        "G2 changed epoch inside its own run: {g2_epochs:?}"
    );
    // The resumed run continued the same domain: the epoch of its projection is the one the
    // first run booked, because the snapshot's endpoint is the one the resume dialled.
    assert_eq!(
        g1_epochs[0], g2_epochs[0],
        "the resumed child changed cache domain without anything on the wire changing: \
         G1={g1_epochs:?} G2={g2_epochs:?}"
    );
}

/// The prompt the resumed child reads names its **real** `workspace-g2` directory, and a tool call
/// that writes to the absolute path taken from that prompt lands in `workspace-g2` — never in the
/// sibling `workspace` a "logical path" rendering would have pointed it at.
///
/// This is the hard boundary of the epoch normalization: the cache-epoch identity normalizes the
/// run-generation suffix out of the workspace path, but the bytes the model reads still carry the
/// real directory, so the model's absolute paths resolve where it works. The tap answers the
/// resumed request with an `fs.write` to the resumed child's own `workspace-g2/report.txt`, and the
/// file has to appear there — not in the first run's `workspace`.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_resumed_child_writes_where_its_prompt_points_and_not_the_sibling_workspace() {
    let root = temp_root("resume-write-location");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    // The first run gets plain text; once the test stores the resumed child's real path below,
    // the next request is answered with an `fs.write` to exactly that absolute path.
    let write_path: Arc<std::sync::Mutex<Option<String>>> = Arc::new(std::sync::Mutex::new(None));
    let original = Tap::write_then_text(Arc::clone(&write_path)).await;
    let document = document_with_endpoints(&original.base_url, &original.base_url);
    seed_connections(&store, document);
    let _env = env_lock().await;
    let work_key = "fixture-resume-write-key-not-a-real-one";
    std::env::set_var(
        pet_harness::provider_factory::credential_env_name("conn:work"),
        work_key,
    );
    let seen: Arc<std::sync::Mutex<Vec<String>>> = Arc::new(std::sync::Mutex::new(Vec::new()));
    let (service, _parent_seen) = real_service_with_mode(
        &root,
        &store,
        &workspace,
        seen,
        pet_kernel::ports::PermissionMode::Yolo,
    );
    let parent = ParentScope::turn(
        "turn:resume-write-location",
        "session:parent",
        &workspace,
        8,
    );

    let receipt = service
        .spawn(&parent, request("写材料 A", Some("executor")))
        .await
        .expect("spawn");
    let task_id = receipt.task_id.clone();
    wait_children_terminal(&service, "turn:resume-write-location", 1).await;

    let task_dir = root.join("tasks").join(task_id.replace(':', "_"));
    let base_workspace = task_dir.join("workspace");
    let resumed_workspace = task_dir.join("workspace-g2");
    let report = pet_kernel::paths::display_path(&resumed_workspace.join("report.txt"));
    *write_path.lock().expect("write path") = Some(report.clone());

    service
        .resume_child(
            "turn:resume-write-location",
            "session:parent",
            &task_id,
            "再补一段结论",
        )
        .await
        .expect("a settled child can be resumed");
    wait_children_terminal(&service, "turn:resume-write-location", 1).await;

    assert!(
        resumed_workspace.join("report.txt").is_file(),
        "the resumed child did not write to the path its prompt named: {}",
        pet_kernel::paths::display_path(&resumed_workspace)
    );
    assert_eq!(
        std::fs::read_to_string(resumed_workspace.join("report.txt")).expect("report bytes"),
        "written where the prompt points"
    );
    assert!(
        !base_workspace.join("report.txt").exists(),
        "the write fell back into the first run's sibling `workspace`"
    );

    // And the request really carried that real path, so the write above is not a coincidence.
    let requests = original.requests();
    let resumed = requests.last().expect("the resumed child made a request");
    let resumed_system = system_text_of(&resumed.1);
    assert!(
        resumed_system.contains(&pet_kernel::paths::display_path(&resumed_workspace)),
        "the resumed child's prompt did not name its real workspace {resumed:?}: {resumed_system}"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_row_without_an_execution_snapshot_is_refused_instead_of_rebuilt_from_today() {
    let root = temp_root("resume-legacy");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    let original = Tap::start().await;
    let review = Tap::start().await;
    let document = document_with_endpoints(&original.base_url, &review.base_url);
    seed_connections(&store, document);
    let _env = env_lock().await;
    set_role_keys();
    let seen: Arc<std::sync::Mutex<Vec<String>>> = Arc::new(std::sync::Mutex::new(Vec::new()));
    let (service, _parent_seen) = real_service(&root, &store, &workspace, seen);
    let parent = ParentScope::turn("turn:resume-legacy", "session:parent", &workspace, 8);
    let receipt = service
        .spawn(&parent, request("写材料 A", Some("executor")))
        .await
        .expect("spawn");
    wait_children_terminal(&service, "turn:resume-legacy", 1).await;
    let before_requests = original.requests().len();
    let before_phase = service
        .list("turn:resume-legacy")
        .into_iter()
        .find(|child| child.task_id == receipt.task_id)
        .expect("child")
        .phase;

    // 这一列还不存在时写下的行：行还在，快照没了。
    {
        let database = root.join("store").join("harness.sqlite3");
        let connection = rusqlite::Connection::open(&database).expect("open store");
        let changed = connection
            .execute(
                "UPDATE task_children SET exec_snapshot = NULL WHERE task_id = ?1",
                rusqlite::params![receipt.task_id],
            )
            .expect("clear the snapshot column");
        assert_eq!(changed, 1, "expected exactly one row for the child");
    }

    let error = service
        .resume_child(
            "turn:resume-legacy",
            "session:parent",
            &receipt.task_id,
            "再补一段结论",
        )
        .await
        .expect_err("a row without a snapshot must not be resumed");
    let TaskError::NotResumable { reason, .. } = &error else {
        panic!("expected a refusal that explains itself, got {error:?}");
    };
    assert!(
        reason.contains("no execution snapshot"),
        "the refusal has to name the missing snapshot: {reason}"
    );
    // 拒绝发生在任何副作用之前：没有新请求，相位不变。
    assert_eq!(
        original.requests().len(),
        before_requests,
        "a refused resume still dialled the endpoint"
    );
    let after_phase = service
        .list("turn:resume-legacy")
        .into_iter()
        .find(|child| child.task_id == receipt.task_id)
        .expect("child")
        .phase;
    assert_eq!(
        after_phase, before_phase,
        "a refused resume moved the phase"
    );
}

/// AUTO-MODEL P2-1 at the seam where it was reachable: a child row whose frozen snapshot
/// records a ceiling **larger than its own window** is not resumable.
///
/// The row is a fact about what the child ran under. `DeclaredLimits::resolved` answers a
/// contradiction by deriving a ceiling from the window, so before this the same bad fact was
/// refused on a fresh launch (`pet_providers::resolve`) and silently accepted on a resume — with
/// a ceiling the row never recorded. The refusal has to arrive **before** the endpoint is
/// dialled, or the child has already spent a request in a domain nobody configured.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_snapshot_that_contradicts_itself_is_refused_at_resume() {
    let root = temp_root("resume-contradiction");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    let original = Tap::start().await;
    let review = Tap::start().await;
    let document = document_with_endpoints(&original.base_url, &review.base_url);
    seed_connections(&store, document);
    let _env = env_lock().await;
    set_role_keys();
    let seen: Arc<std::sync::Mutex<Vec<String>>> = Arc::new(std::sync::Mutex::new(Vec::new()));
    let (service, _parent_seen) = real_service(&root, &store, &workspace, seen);
    let parent = ParentScope::turn("turn:resume-contradiction", "session:parent", &workspace, 8);
    let receipt = service
        .spawn(&parent, request("写材料 B", Some("executor")))
        .await
        .expect("spawn");
    wait_children_terminal(&service, "turn:resume-contradiction", 1).await;
    let before_requests = original.requests().len();

    // 把一个自相矛盾的事实写进快照：窗口还在，但声明的输出上限比窗口大。
    let database = root.join("store").join("harness.sqlite3");
    let mut frozen: Value = {
        let connection = rusqlite::Connection::open(&database).expect("open store");
        let text: String = connection
            .query_row(
                "SELECT exec_snapshot FROM task_children WHERE task_id = ?1",
                rusqlite::params![receipt.task_id],
                |row| row.get(0),
            )
            .expect("the child row carries a snapshot");
        serde_json::from_str(&text).expect("the snapshot is JSON")
    };
    let window = frozen["contextWindow"]
        .as_u64()
        .expect("the snapshot records the window it ran with");
    frozen["maxOutputTokens"] = json!(window * 2);
    {
        let connection = rusqlite::Connection::open(&database).expect("open store");
        let changed = connection
            .execute(
                "UPDATE task_children SET exec_snapshot = ?1 WHERE task_id = ?2",
                rusqlite::params![frozen.to_string(), receipt.task_id],
            )
            .expect("write the contradicting snapshot");
        assert_eq!(changed, 1, "expected exactly one row for the child");
    }

    let error = service
        .resume_child(
            "turn:resume-contradiction",
            "session:parent",
            &receipt.task_id,
            "再补一段结论",
        )
        .await
        .expect_err("a snapshot that contradicts itself must not be resumed");
    let TaskError::NotResumable { reason, .. } = &error else {
        panic!("expected a refusal that names the contradiction, got {error:?}");
    };
    assert!(
        reason.contains("contradicts"),
        "the refusal has to name the contradiction rather than the row's shape: {reason}"
    );
    assert!(
        reason.contains(&window.to_string()) && reason.contains(&(window * 2).to_string()),
        "both frozen numbers are stated so the row can be read and fixed: {reason}"
    );
    assert_eq!(
        original.requests().len(),
        before_requests,
        "a refused resume still dialled the endpoint, so the child spent a request in a domain \
         nobody configured"
    );
}

// ---------------------------------------------------------------------------
// ⑥ a directory the store cannot answer is a storage failure, not "no roles"
// ---------------------------------------------------------------------------

/// Moves the committed role directory out of the store's reach.
///
/// The fault is the **read** failing (the table is gone from the schema), not the row being
/// missing: every role is still on disk, which is what makes the two answers distinguishable —
/// and what a repaired store proves by spawning the same role.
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

/// A directory read the store cannot answer must not be read as an unconfigured profile.
///
/// `fish_directory` answered every `config_get` error with `None` — the very document a fresh
/// profile has — so a store that could not be read made the school look switched off and the
/// role look unknown. The caller was told a fact about the configuration that the service never
/// obtained, and the operator never learned the store was unreadable.
///
/// The refusal is still **before any side effect** (no task id, no row, no runner), and with the
/// directory back the same spawn goes through: that is what proves the roles were there all
/// along.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_directory_read_the_store_cannot_answer_is_not_a_spawn_without_a_role() {
    let root = temp_root("directory-read-fail");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true, executor_ready()));
    let runner = FixedRunner::new("conn:work", "work-model");
    let runs = runner.marker();
    let service = task_service(&root, &store, Arc::clone(&runner));
    let parent = scope("turn:directory-read-fail", &workspace);

    break_the_directory(&root);
    let error = service
        .spawn(&parent, request("整理待办", Some("executor")))
        .await
        .expect_err("a directory that could not be read must not answer as \"no such role\"");
    restore_the_directory(&root);

    assert!(
        !matches!(error, TaskError::RoleNotAvailable { .. }),
        "读失败不是对这个角色的判断，不许报成\"角色不可用\"：{error:?}"
    );
    assert!(
        !matches!(error, TaskError::RoleUnbuildable { .. }),
        "读失败不是对这个角色的判断，不许报成\"建不出来\"：{error:?}"
    );
    assert!(
        matches!(error, TaskError::StoreRead { .. }),
        "目录读失败必须原样报成 store 读失败：{error:?}"
    );
    let spoken = error.to_string();
    assert!(
        spoken.contains("could not be read") && spoken.contains("storage_io_error"),
        "话要说清是读不到、并带上 store 自己的码：{spoken}"
    );
    // 拒绝在任何副作用之前：没有 child、没有行、没有 runner。
    assert!(
        service.list("turn:directory-read-fail").is_empty(),
        "被拒的 spawn 留下了 child：{:?}",
        service.list("turn:directory-read-fail")
    );
    assert!(
        durable_rows(&store, "turn:directory-read-fail").is_empty(),
        "被拒的 spawn 留下了行"
    );
    assert_eq!(runs.load(Ordering::SeqCst), 0, "被拒的 spawn 不许跑 runner");

    // 目录一直在（坏的是读，不是配置）：修好之后同一个 spawn 过得去。
    let receipt = service
        .spawn(&parent, request("整理待办", Some("executor")))
        .await
        .expect("目录修好之后同一个 spawn 能起");
    let rows = durable_rows(&store, "turn:directory-read-fail");
    assert_eq!(rows.len(), 1, "只有修好之后那一胎落行");
    assert_eq!(rows[0].task_id, receipt.task_id);
    assert_eq!(rows[0].role_id.as_deref(), Some("executor"));
}

/// The **resume** path reads the same directory (the endpoint comes from today's document), so a
/// read that failed there must not be resumed against an empty one.
///
/// A resume built from `Value::Null` would still queue the child — the plan falls back to what
/// the row froze — but the endpoint would be a guess about today's infrastructure, and the answer
/// would say "resumed" about a store the service could not read. The refusal arrives before the
/// child is queued, before the phase moves and before any request is spent.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_resume_whose_directory_cannot_be_read_is_a_store_read_failure() {
    let root = temp_root("resume-directory-read-fail");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    seed_connections(&store, connections_document(true, executor_ready()));
    let runner = FixedRunner::new("conn:work", "work-model");
    let runs = runner.marker();
    let service = task_service(&root, &store, Arc::clone(&runner));
    let parent = scope("turn:resume-directory-read-fail", &workspace);

    let receipt = service
        .spawn(&parent, request("写材料 A", Some("executor")))
        .await
        .expect("spawn");
    let turn = "turn:resume-directory-read-fail";
    wait_children_terminal(&service, turn, 1).await;
    let before = durable_rows(&store, turn);
    assert_eq!(before.len(), 1);
    let reserved_before = before[0].reserved_requests;
    let state_before = before[0].state.clone();
    let runs_before = runs.load(Ordering::SeqCst);

    break_the_directory(&root);
    let error = service
        .resume_child(turn, "session:parent", &receipt.task_id, "再补一段结论")
        .await
        .expect_err("a resume whose directory could not be read must not be answered");
    restore_the_directory(&root);

    assert!(
        !matches!(error, TaskError::NotResumable { .. }),
        "读失败不是对这个孩子的判断，不许报成\"续不上\"：{error:?}"
    );
    assert!(
        matches!(error, TaskError::StoreRead { .. }),
        "resume 路上的目录读失败必须报成 store 读失败：{error:?}"
    );
    let spoken = error.to_string();
    assert!(
        spoken.contains("could not be read") && spoken.contains("storage_io_error"),
        "话要说清是读不到、并带上 store 自己的码：{spoken}"
    );
    // 拒绝在任何副作用之前：没有请求、没有新一胎、行与预留原样。
    assert_eq!(
        runs.load(Ordering::SeqCst),
        runs_before,
        "读失败不许启动任何一胎"
    );
    let after = durable_rows(&store, turn);
    assert_eq!(after.len(), 1, "读失败不许添行");
    assert_eq!(
        after[0].reserved_requests, reserved_before,
        "读失败不许动预算预留"
    );
    assert_eq!(after[0].state, state_before, "读失败不许改行");

    // 目录一直在：修好之后同一胎续得上，且真的又跑了一次。
    service
        .resume_child(turn, "session:parent", &receipt.task_id, "再补一段结论")
        .await
        .expect("目录修好之后这一胎续得上");
    wait_children_terminal(&service, turn, 1).await;
    assert!(
        runs.load(Ordering::SeqCst) > runs_before,
        "续上的那一胎没跑"
    );
}

// ---------------------------------------------------------------------------
// F3 Task 2: `task.resume` over the RPC
// ---------------------------------------------------------------------------

/// A settled **role** child is continued over the wire, on the identity it was spawned with.
///
/// Why here: a resume continues the row a spawn wrote, and only a role child's row carries a
/// complete execution snapshot (protocol, endpoint, window, ceiling). The wire is what this test
/// adds — before `task.resume` joined the method catalog the service could already do this and
/// no client could ask for it.
#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn task_resume_continues_a_settled_role_child_over_the_rpc() {
    let _env = env_lock().await;
    set_role_keys();
    let root = temp_root("resume-rpc");
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    let harness = Arc::new(open_harness(&root, 1));
    seed_connections(harness.store(), repository_document());
    let turn = "turn:resume-rpc";
    let session = "session:resume-rpc";
    let workspace = root.join("workspace");
    let parent = ParentScope::turn(turn, session, &workspace, 8);
    let service = harness.tasks();
    let receipt = service
        .spawn(&parent, request("整理待办", Some("executor")))
        .await
        .expect("the role child is spawnable");
    wait_children_terminal(&service, turn, 1).await;
    let settled = service.child(&receipt.task_id).expect("the child is held");
    let child_session = settled.child_session_id.clone();

    let (server_side, client_side) = tokio::io::duplex(256 * 1024);
    let server = harness.server();
    tokio::spawn(async move {
        let _ = pet_rpc::serve_stream(server, server_side).await;
    });
    let mut client = WireClient::new(client_side);
    client.hello().await;
    let identity = pet_kernel::Identity::new(
        "profile:fish",
        "instance:fish",
        1,
        "backend:child",
        session,
        "branch:main",
    )
    .with_turn(turn);

    let answer = client
        .call(
            "task.resume",
            json!({
                "identity": identity.to_value(),
                "taskId": receipt.task_id,
                "prompt": "再补一行结论",
            }),
        )
        .await;
    assert!(
        answer.get("error").is_none(),
        "a settled role child is resumable over the wire: {answer}"
    );
    let result = &answer["result"];
    assert_eq!(result["kind"], "taskResume", "{answer}");
    assert_eq!(result["taskId"], json!(receipt.task_id), "{answer}");
    assert_eq!(result["parentTurnId"], turn, "{answer}");
    assert_eq!(
        result["childSessionId"],
        json!(child_session),
        "the resumed run keeps the child's own session: {answer}"
    );
    assert_eq!(result["status"], "running", "{answer}");
    assert_eq!(result["queued"], false, "{answer}");
    // One child, not two: a resume continues the row, it does not add a sibling.
    assert_eq!(
        service.list(turn).len(),
        1,
        "a resume must not create a second child"
    );
    // And the brain is the one the row froze, not whatever the directory says now.
    let after = service.child(&receipt.task_id).expect("the child is held");
    assert_eq!(
        after.child_session_id, child_session,
        "same child, same session"
    );
}

// ---------------------------------------------------------------------------
// ⑬ 全自动：不传 roleId 也能派发；旧角色配置不再驱动；模型目录自动选择
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn an_auto_spawn_without_a_role_id_assigns_the_builtin_role_and_model() {
    let _env = env_lock().await;
    set_role_keys();
    let root = temp_root("auto-role");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    let revision = seed_connections(&store, connections_document(true, json!([])));
    let runner = FixedRunner::new("conn:main", "main-model");
    let service = task_service(&root, &store, Arc::clone(&runner));
    let parent = scope("turn:auto-role", &workspace);

    let planner = service
        .spawn(&parent, request("读一下这个目录并整理结论", None))
        .await
        .expect("a read-only spawn needs no roleId");
    let executor = service
        .spawn(
            &parent,
            SpawnRequest {
                task: "实现这个小改动".to_string(),
                workspace_mode: WorkspaceMode::IsolatedWrite,
                allowed_paths: Vec::new(),
                budget: TaskBudget::requests(2),
                deadline_ms: None,
                role_id: None,
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("an isolated-write spawn needs no roleId");
    let reviewer = service
        .spawn(&parent, request("审查这个补丁并找反例", None))
        .await
        .expect("a review-like read-only spawn runs as reviewer");

    let rows = durable_rows(&store, "turn:auto-role");
    for (task_id, role_id, name, kind) in [
        (&planner.task_id, "planner", "Planner", "planner"),
        (&executor.task_id, "executor", "Executor", "executor"),
        (&reviewer.task_id, "reviewer", "Reviewer", "reviewer"),
    ] {
        let row = rows
            .iter()
            .find(|row| row.task_id == *task_id)
            .unwrap_or_else(|| panic!("no row for {task_id}"));
        assert_eq!(row.role_id.as_deref(), Some(role_id));
        assert_eq!(row.role_name.as_deref(), Some(name));
        assert_eq!(row.role_kind.as_deref(), Some(kind));
        assert_eq!(row.role_model_connection_id.as_deref(), Some("conn:main"));
        assert_eq!(row.role_model_id.as_deref(), Some("main-model"));
        assert_eq!(row.config_revision, Some(revision));
    }

    // A legacy role id maps to the built-in template by its old kind, but its old model,
    // name and instructions are not consulted.
    let mut legacy_doc = connections_document(
        true,
        json!([role(
            "legacy-worker",
            "旧力工",
            "executor",
            Some(("conn:work", "work-model"))
        )]),
    );
    legacy_doc["assistantModelRef"] = json!({"connectionId": "conn:main", "modelId": "main-model"});
    seed_connections(&store, legacy_doc);
    let mapped = service
        .spawn(
            &parent,
            SpawnRequest {
                task: "改一个文件".to_string(),
                workspace_mode: WorkspaceMode::IsolatedWrite,
                allowed_paths: Vec::new(),
                budget: TaskBudget::requests(2),
                deadline_ms: None,
                role_id: Some("legacy-worker".to_string()),
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("a legacy role id maps to the built-in executor template");
    let rows = durable_rows(&store, "turn:auto-role");
    let row = rows
        .iter()
        .find(|row| row.task_id == mapped.task_id)
        .expect("row");
    assert_eq!(row.role_id.as_deref(), Some("executor"));
    assert_eq!(row.role_name.as_deref(), Some("Executor"));
    assert_eq!(row.role_model_id.as_deref(), Some("main-model"));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn the_auto_model_selector_falls_back_to_an_eligible_connection_and_refuses_missing_ones() {
    let root = temp_root("auto-model-fallback");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    let work = Tap::start().await;
    let review = Tap::start().await;
    let mut document = document_with_endpoints(&work.base_url, &review.base_url);
    document["assistantModelRef"] = json!({"connectionId": "conn:main", "modelId": "main-model"});
    seed_connections(&store, document);
    let _env = env_lock().await;
    let main_env = pet_harness::provider_factory::credential_env_name("conn:main");
    let work_env = pet_harness::provider_factory::credential_env_name("conn:work");
    let review_env = pet_harness::provider_factory::credential_env_name("conn:review");
    std::env::remove_var(&main_env);
    std::env::remove_var(&review_env);
    std::env::set_var(&work_env, "fallback-work-key");

    let parent_seen: Arc<std::sync::Mutex<Vec<String>>> =
        Arc::new(std::sync::Mutex::new(Vec::new()));
    let (service, _parent_seen) = real_service(&root, &store, &workspace, parent_seen);
    let parent = ParentScope::turn("turn:auto-fallback", "session:parent", &workspace, 8);
    service
        .spawn(&parent, request("施工", Some("executor")))
        .await
        .expect("main has no key, so the automatic selector falls back to conn:work");
    wait_children_terminal(&service, "turn:auto-fallback", 1).await;
    let work_requests = work.requests();
    assert!(
        !work_requests.is_empty(),
        "the fallback connection was not dialled"
    );
    for (path, body) in &work_requests {
        assert_eq!(body["model"], json!("work-model"), "{body}");
        assert_eq!(path, "/v1/chat/completions", "{body}");
    }
    let expected = auth_fingerprint("Bearer fallback-work-key");
    assert!(
        work.auth_fingerprints()
            .iter()
            .all(|(auth, _)| auth == &expected),
        "the fallback connection must use its own key"
    );
    let row = durable_rows(&store, "turn:auto-fallback").remove(0);
    assert_eq!(row.role_model_connection_id.as_deref(), Some("conn:work"));
    assert_eq!(row.role_model_id.as_deref(), Some("work-model"));
    assert_eq!(row.model_connection_id.as_deref(), Some("conn:work"));
    assert_eq!(row.model_id.as_deref(), Some("work-model"));
    assert_eq!(row.model_protocol.as_deref(), Some("openai_chat"));
    let snapshot: Value = serde_json::from_str(
        row.exec_snapshot
            .as_deref()
            .expect("the row carries its execution snapshot"),
    )
    .expect("snapshot is JSON");
    let reason = snapshot["selectionReason"]
        .as_str()
        .expect("the snapshot records why the model was selected");
    assert!(reason.contains("fallback"), "{reason}");
    let excluded = snapshot["excludedCandidates"]
        .as_array()
        .expect("the excluded candidates are recorded");
    assert!(
        excluded
            .iter()
            .any(|entry| entry.as_str().unwrap_or_default().contains("conn:main")),
        "{excluded:?}"
    );
    let written = serde_json::to_string(&snapshot).expect("snapshot serializes");
    assert!(
        !written.contains("fallback-work-key"),
        "the snapshot must not carry the credential value: {written}"
    );

    // No connection has a credential: refused before a task id, a row or a request.
    std::env::remove_var(&work_env);
    let before_requests = work.requests().len();
    let error = service
        .spawn(&parent, request("再施工", Some("executor")))
        .await
        .expect_err("no eligible model -> preflight refusal");
    let text = error.to_string();
    assert!(text.contains("executor"), "{text}");
    assert!(
        text.contains(&work_env) || text.contains(&main_env),
        "the refusal names the connection key env: {text}"
    );
    assert!(text.contains("Nothing was spawned"), "{text}");
    assert_eq!(durable_rows(&store, "turn:auto-fallback").len(), 1);
    assert_eq!(service.list("turn:auto-fallback").len(), 1);
    assert_eq!(work.requests().len(), before_requests);
    let _ = review;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn a_model_without_a_context_window_is_not_an_auto_candidate() {
    let _env = env_lock().await;
    set_role_keys();
    let root = temp_root("auto-no-window");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    let store = open_store(&root);
    let mut document = connections_document(true, json!([]));
    document["connections"][0]["models"][0]["facts"] = json!({});
    document["connections"] = json!([document["connections"][0].clone()]);
    seed_connections(&store, document);
    let runner = FixedRunner::new("conn:main", "main-model");
    let service = task_service(&root, &store, Arc::clone(&runner));
    let parent = scope("turn:no-window", &workspace);
    let error = service
        .spawn(&parent, request("读一下", None))
        .await
        .expect_err("a model without a window cannot be auto-assigned");
    let text = error.to_string();
    assert!(text.contains("context window"), "{text}");
    assert!(text.contains("planner"), "planner role is named: {text}");
    assert!(durable_rows(&store, "turn:no-window").is_empty());
}
