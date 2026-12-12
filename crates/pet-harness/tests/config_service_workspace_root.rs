//! The workspace half of "needs a restart": the **root** is a launch fact too.
//!
//! Both halves of a workspace are fixed at launch — `--workspace-id` decides what memory rows
//! are filed under, and `--workspace` decides the root every tool resolves against
//! (`policy.workspace_root` is cloned from the launch policy; a stored document can never move
//! it). A save that moves either half cannot take effect in this process, so the answer is
//! `restart_required`. Comparing identities alone calls "same workspace, new directory"
//! applied, and then the panel claims a move that never happened while tools keep working in
//! the old tree.
//!
//! The other half of the same question is *whether this save says anything about the
//! workspace at all*: a save about tiers must not be blamed for a document that already
//! disagreed with the launch before it landed (that is `a_stated_workspace_needs_a_restart…`),
//! and a fresh profile's first save — which states the facts the process already runs with —
//! still takes effect immediately (that is `the_first_save_that_matches_the_launch_facts…`;
//! the eleven `config_service` seeds depend on that same branch).

use std::path::{Path, PathBuf};

use pet_harness::config_service::{
    Activation, ConfigService, LiveState, PatchReply, PatchRequest, RuntimeFacts, StorePolicySource,
};
use pet_loop::LivePolicy;
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};
use serde_json::{json, Value};

const LAUNCH_ROOT: &str = "D:/fake/workspace";
const MOVED_ROOT: &str = "D:/fake/moved";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-workspace-root-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("create temp root");
    root
}

fn open(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root,
        "profile:test",
        "instance:writer",
        1,
    ))
    .expect("store opens")
}

fn connections() -> Value {
    json!({
        "connections": [{
            "connectionId": "conn:one",
            "label": "OpenAI 兼容",
            "protocol": "openai_chat",
            "baseUrl": "https://api.example.invalid/v1",
            "credentialRef": "provider/one",
            "models": [{"id": "exact-model-a"}]
        }],
        "assistantModelRef": {"connectionId": "conn:one", "modelId": "exact-model-a"},
        "sessionModelRefs": {}
    })
}

fn execution(workspace_id: &str, canonical_path: &str, registry: Option<Value>) -> Value {
    let mut document = json!({
        "workspace": {"workspaceId": workspace_id, "canonicalPath": canonical_path},
        "execTier": "workspace",
        "approvalMode": "ask",
        "budgets": {"maxRequests": 40, "maxInputTokens": 400000, "maxOutputTokens": 32000, "maxWallClockSeconds": 1800},
        "disabledTools": [],
        "hostServices": {"webSearchEngine": "none"}
    });
    if let Some(entries) = registry {
        document["workspaces"] = entries;
    }
    document
}

fn entry(workspace_id: &str, canonical_path: &str, former: Value) -> Value {
    json!({
        "workspaceId": workspace_id,
        "canonicalPath": canonical_path,
        "formerPaths": former,
        "registeredAt": "2026-11-18T00:00:00.000Z"
    })
}

fn save(service: &ConfigService, document: Value, mutation_id: &str) -> PatchReply {
    service
        .patch(
            PatchRequest {
                namespace: ConfigService::EXECUTION.to_string(),
                expected_revision: None,
                patch: document,
                mutation_id: mutation_id.to_string(),
            },
            &LiveState::idle(),
        )
        .expect("patch")
}

fn patch_at(
    service: &ConfigService,
    document: Value,
    revision: u64,
    mutation_id: &str,
) -> PatchReply {
    service
        .patch(
            PatchRequest {
                namespace: ConfigService::EXECUTION.to_string(),
                expected_revision: Some(revision),
                patch: document,
                mutation_id: mutation_id.to_string(),
            },
            &LiveState::idle(),
        )
        .expect("patch")
}

/// 启动事实：身份**和**运行根都冻结（`workspace_root` 是要新增的那个字段）。
fn launched(store: Store, workspace_id: &str, workspace_root: &str) -> ConfigService {
    ConfigService::new(store).with_runtime(RuntimeFacts {
        connection_id: None,
        provider_id: None,
        auth_mode: None,
        workspace_id: Some(workspace_id.to_string()),
        workspace_root: Some(workspace_root.to_string()), // ← 今天没有这个字段
    })
}

fn committed(reply: PatchReply) -> pet_harness::config_service::Committed {
    let PatchReply::Committed(committed) = reply else {
        panic!("expected a commit, got {reply:?}");
    };
    committed
}

/// R1（RED）：同一个身份换了地址，运行根却没动——保存不许说"已生效"。
///
/// 这是重绑定（A→B 保留 ID）之后的保存：`workspaceId` 前后相同，所以今天的判据直接
/// 返回 `false`，答案是 `applied`。而 `policy.workspace_root` 仍是启动时的 A，工具与
/// `runtime.describe.workspaceRoot` 也仍是 A：配置说的和进程做的不是一个目录。
#[test]
fn a_same_id_move_needs_a_restart_because_the_running_root_did_not_move() {
    let root = temp_root("same-id-new-root");
    let store = open(&root);
    let service = launched(store.clone(), "ws:one", LAUNCH_ROOT);
    committed(save(
        &service,
        execution("ws:one", LAUNCH_ROOT, None),
        "mutation:seed",
    ));

    let moved = patch_at(
        &service,
        json!({
            "workspace": {"workspaceId": "ws:one", "canonicalPath": MOVED_ROOT},
            "workspaces": [entry("ws:one", MOVED_ROOT, json!([LAUNCH_ROOT]))]
        }),
        1,
        "mutation:same-id-move",
    );

    assert_eq!(
        committed(moved).activation,
        Activation::RestartRequired,
        "身份没换，但运行根换了：这个进程仍在 {LAUNCH_ROOT} 里干活，\
         说 `applied` 就是宣称一次没有发生的移动"
    );
}

/// R2（RED）：文档已经是 CAS 赢家的状态，而这一进程仍持败方身份。
///
/// 复现场景：启动时两个窗口抢登记，A 写了 `ws:winner` 并落盘；这个进程是那一轮的败方，
/// 带着 `ws:loser` 起来（例如它先拿到了自己的 `--workspace-id`）。之后设置页每次保存都会
/// 把同一个 `workspace` 再写一遍——前后值**完全一样**，所以今天判据返回 `false`、
/// 答案是 `applied`。可文档里的身份在这个进程里从来没有生效过。
#[test]
fn a_stated_workspace_needs_a_restart_when_this_process_holds_another_identity() {
    let root = temp_root("cas-loser");
    let store = open(&root);
    // 赢家把文档写成 ws:winner（一个没有启动事实的进程写它，正是"文档就是身份来源"的那条路）
    committed(save(
        &ConfigService::new(store.clone()),
        execution("ws:winner", LAUNCH_ROOT, None),
        "mutation:winner",
    ));
    // 这个进程带着败方的身份起来。
    let loser = launched(store, "ws:loser", LAUNCH_ROOT);

    let restated = patch_at(
        &loser,
        json!({"workspace": {"workspaceId": "ws:winner", "canonicalPath": LAUNCH_ROOT}}),
        1,
        "mutation:restate-winner",
    );

    assert_eq!(
        committed(restated).activation,
        Activation::RestartRequired,
        "文档写的是 ws:winner，这个进程手里是 ws:loser：保存不许宣称运行身份已经追上赢家"
    );
}

/// R3（GUARD，今天必须绿）：首次保存写的就是这个进程正在跑的 (id, root) → 即时生效。
///
/// 这是 11 条 `seed` 依赖的那一格：新用户第一次配工作区不能被"重启后生效"拦。
#[test]
fn the_first_save_that_matches_the_launch_facts_takes_effect_now() {
    let root = temp_root("first-save");
    let store = open(&root);
    let service = launched(store, "ws:one", LAUNCH_ROOT);
    service
        .patch(
            PatchRequest {
                namespace: ConfigService::CONNECTIONS.to_string(),
                expected_revision: None,
                patch: connections(),
                mutation_id: "mutation:seed-connections".to_string(),
            },
            &LiveState::idle(),
        )
        .expect("seed connections");

    let first = committed(save(
        &service,
        execution("ws:one", LAUNCH_ROOT, None),
        "mutation:first",
    ));

    assert_eq!(first.activation, Activation::Applied);
    assert!(!first.revoke_immediate);
    assert_eq!(first.revision, 1);
}

/// R4（GUARD，今天必须绿）：没有启动事实的进程，文档就是它报出来的身份。
///
/// 兼容分支：这类进程写不了 workspace 记忆（`scope_not_owned`），`describe` 回读文档。
/// 修 R1/R2 时**不许**顺手把这条也判成重启——那会把 11 条 `seed` 重新判红。
#[test]
fn without_a_launch_fact_the_document_is_the_identity() {
    let root = temp_root("no-fact");
    let store = open(&root);
    let service = ConfigService::new(store); // 没有 RuntimeFacts
    committed(save(
        &service,
        execution("ws:one", LAUNCH_ROOT, None),
        "mutation:first",
    ));
    let moved = committed(patch_at(
        &service,
        json!({"workspace": {"workspaceId": "ws:one", "canonicalPath": MOVED_ROOT}}),
        1,
        "mutation:move-no-fact",
    ));
    assert_eq!(
        moved.activation,
        Activation::Applied,
        "没有启动事实可被推翻：文档变了，describe 跟着变，就是即时生效"
    );
}

/// R5（GUARD，今天绿）：文档搬不动运行根。
///
/// `StorePolicySource::policy_now` 只把档位/禁用工具叠到启动 policy 上，`workspace_root`
/// 保持启动值。这条钉住"根是启动事实"——R1 的判据必须以它为前提，不能改成从文档读根。
#[test]
fn the_stored_document_cannot_move_the_running_root() {
    let root = temp_root("policy-root");
    let store = open(&root);
    let service = ConfigService::new(store.clone());
    committed(save(
        &service,
        execution("ws:one", LAUNCH_ROOT, None),
        "mutation:seed",
    ));
    committed(patch_at(
        &service,
        json!({
            "workspace": {"workspaceId": "ws:one", "canonicalPath": MOVED_ROOT},
            "workspaces": [entry("ws:one", MOVED_ROOT, json!([LAUNCH_ROOT]))]
        }),
        1,
        "mutation:move",
    ));

    let source = StorePolicySource::new(
        store,
        PolicyConfig::for_workspace(LAUNCH_ROOT, 1),
        "ws:launch",
        vec![],
    );
    assert_eq!(
        source.policy_now().workspace_root,
        LAUNCH_ROOT,
        "policy root 是启动事实：文档只能收窄能力，不能把这个进程搬走"
    );
}
