//! L2 撤销的**可读事实**：`rewind.read` 必须如实回答"这一轮到底能不能撤"。
//!
//! 六种结论各有正面依据，任何两种都不许合并成一句话：
//!
//! * `no_record`   —— 这个轮次根本没有撤销记录；
//! * `in_progress` —— 源轮还没有可信终态；
//! * `no_effect`   —— 有持久证据证明**没越过执行屏障**（从没准备发布）；
//! * `uncertain`   —— 越过屏障但没有可信改后凭据（W3）：即使事后看到旧内容也不许倒推"没写过"；
//! * `ready`       —— 有可信改后凭据；部分路径不可撤时仍为 `ready`，原因逐文件给出；
//! * `expired`     —— 这一轮的撤销副本已过保留期（`entries` 为空，绝不说成"没改过"）。
//!
//! 时钟是注入的（`availability_at(now)`），不等七天也不改系统时钟；物理清理由 store
//! 的回收用例覆盖，这里钉的是**读**的判定与受理的拒绝。

use pet_harness::rewind_service::RewindService;
use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::canonical::{payload_digest, sha256_digest};
use pet_kernel::event::OperationState;
use pet_kernel::time::now_epoch_millis;
use pet_kernel::Identity;
use pet_rpc::Backend;
use pet_store::{Store, StoreOptions};
use serde_json::{json, Value};

const PROFILE: &str = "profile:rewind-l2";
const INSTANCE: &str = "instance:rewind-l2";
const SESSION: &str = "session:rewind";
const BRANCH: &str = "branch:main";
const RETENTION_SECONDS: u64 = 604_800;

fn root(tag: &str) -> std::path::PathBuf {
    let path = std::env::temp_dir().join(format!(
        "l2-availability-{tag}-{}-{}",
        std::process::id(),
        now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&path);
    std::fs::create_dir_all(path.join("workspace")).unwrap();
    path
}

fn identity(session: &str, turn: &str) -> Identity {
    let mut identity = Identity::new(PROFILE, INSTANCE, 1, "backend:default", session, BRANCH);
    identity.turn_id = Some(turn.to_string());
    identity
}

fn open_store(root: &std::path::Path) -> Store {
    Store::open(
        StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1).with_retention(
            pet_store::RetentionPolicy::from_limits(100_000, RETENTION_SECONDS),
        ),
    )
    .unwrap()
}

/// 真实的改前引用形状（`BlobRef`）：`digest` + `blobId` 两件齐了才算"还有记录引用它"。
fn blob_ref(bytes: &[u8]) -> Value {
    serde_json::to_value(pet_kernel::BlobRef::from_digest(
        &sha256_digest(bytes),
        bytes.len() as u64,
        None,
    ))
    .unwrap()
}

fn target(path: &str) -> Value {
    json!({"normalized": path, "versionState": "present"})
}

fn settle(
    store: &Store,
    identity: &Identity,
    operation: &str,
    entries_before: Value,
    entries_after: Value,
    blobs: Vec<Vec<u8>>,
) {
    let mut row = identity.clone();
    row.operation_id = Some(operation.to_string());
    store
        .rewind_prepare(
            row.clone(),
            json!({"identity": row, "status": "prepared", "entries": entries_before}),
            blobs,
        )
        .unwrap();
    store
        .rewind_save(
            row.clone(),
            json!({"identity": row, "status": "settled", "entries": entries_after}),
            false,
        )
        .unwrap();
}

fn avail(service: &RewindService, identity: &Identity, turn: &str) -> (String, Vec<Value>) {
    let answer = service.availability(identity, turn).unwrap();
    (answer.availability.to_string(), answer.entries)
}

#[test]
fn nothing_recorded_reads_as_no_record() {
    let root = root("none");
    let store = open_store(&root);
    let service = RewindService(store.clone());
    let source = identity(SESSION, "turn:empty");
    store
        .record_turn_start(&source, "turn:empty", None)
        .unwrap();
    store
        .record_turn_terminal("turn:empty", "completed", "event:t")
        .unwrap();
    let (availability, entries) = avail(&service, &source, "turn:empty");
    assert_eq!(availability, "no_record");
    assert!(entries.is_empty());
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_source_turn_without_a_terminal_reads_as_in_progress() {
    let root = root("progress");
    let store = open_store(&root);
    let service = RewindService(store.clone());
    let source = identity(SESSION, "turn:running");
    store
        .record_turn_start(&source, "turn:running", None)
        .unwrap();
    settle(
        &store,
        &source,
        "operation:write",
        json!([{"target": target("note.txt"), "before": blob_ref(b"A")}]),
        json!([{"target": target("note.txt"), "before": blob_ref(b"A"),
                "after": {"state": "file", "digest": sha256_digest(b"B")}}]),
        vec![b"A".to_vec()],
    );
    let (availability, _entries) = avail(&service, &source, "turn:running");
    assert_eq!(availability, "in_progress");
    // 不是靠"把行藏起来"：行还在，只是不能说这一轮已经有结论。
    assert_eq!(store.rewind_read(&source, "turn:running").unwrap().len(), 1);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_write_that_never_crossed_the_execute_barrier_reads_as_no_effect() {
    let root = root("w1");
    let store = open_store(&root);
    let service = RewindService(store.clone());
    let source = identity(SESSION, "turn:w1");
    store.record_turn_start(&source, "turn:w1", None).unwrap();
    store
        .record_turn_terminal("turn:w1", "failed", "event:t")
        .unwrap();
    // `prepared` 行 + operation 停在 authorized：持久证据说执行屏障没越过。
    let mut row = source.clone();
    row.operation_id = Some("operation:write".into());
    store
        .rewind_prepare(
            row.clone(),
            json!({"identity": row, "status": "prepared",
                   "entries": [{"target": target("note.txt"), "before": blob_ref(b"A")}]}),
            vec![b"A".to_vec()],
        )
        .unwrap();
    store
        .set_operation_state(&row, "operation:write", OperationState::Authorized, None)
        .unwrap();

    let (availability, entries) = avail(&service, &source, "turn:w1");
    assert_eq!(availability, "no_effect");
    assert_eq!(entries.len(), 1);
    assert_eq!(entries[0]["status"], "not_applied");
    assert!(
        entries[0].get("after").is_none(),
        "没越过发布就没有改后凭据，不许凭空造一个"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_write_that_crossed_the_barrier_without_a_credential_reads_as_uncertain() {
    let root = root("w3");
    let store = open_store(&root);
    let service = RewindService(store.clone());
    let source = identity(SESSION, "turn:w3");
    store.record_turn_start(&source, "turn:w3", None).unwrap();
    store
        .record_turn_terminal("turn:w3", "failed", "event:t")
        .unwrap();
    let mut row = source.clone();
    row.operation_id = Some("operation:write".into());
    store
        .rewind_prepare(
            row.clone(),
            json!({"identity": row, "status": "prepared",
                   "entries": [{"target": target("note.txt"), "before": blob_ref(b"A")}]}),
            vec![b"A".to_vec()],
        )
        .unwrap();
    store
        .set_operation_state(&row, "operation:write", OperationState::Started, None)
        .unwrap();

    let (availability, entries) = avail(&service, &source, "turn:w3");
    assert_eq!(availability, "uncertain");
    assert_eq!(entries[0]["status"], "unverified");
    assert!(entries[0].get("after").is_none());
    // 未知不许变成"没改过"，也不许变成"可撤"。
    assert_ne!(availability, "no_effect");
    assert_ne!(availability, "ready");
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_settled_write_without_a_credential_stays_uncertain_even_when_the_file_looks_old() {
    // W3 的保守规则：事后看到 A 也不倒推"从没写过"。
    let root = root("settled-unknown");
    let store = open_store(&root);
    let service = RewindService(store.clone());
    let source = identity(SESSION, "turn:unknown");
    store
        .record_turn_start(&source, "turn:unknown", None)
        .unwrap();
    store
        .record_turn_terminal("turn:unknown", "failed", "event:t")
        .unwrap();
    settle(
        &store,
        &source,
        "operation:write",
        json!([{"target": target("note.txt"), "before": blob_ref(b"A")}]),
        json!([{"target": target("note.txt"), "before": blob_ref(b"A")}]),
        vec![b"A".to_vec()],
    );
    let (availability, entries) = avail(&service, &source, "turn:unknown");
    assert_eq!(availability, "uncertain");
    assert_eq!(entries[0]["status"], "unverified");
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_partly_restorable_turn_reads_as_ready_with_a_per_file_reason() {
    let root = root("partial");
    let store = open_store(&root);
    let service = RewindService(store.clone());
    let source = identity(SESSION, "turn:partial");
    store
        .record_turn_start(&source, "turn:partial", None)
        .unwrap();
    store
        .record_turn_terminal("turn:partial", "completed", "event:t")
        .unwrap();
    settle(
        &store,
        &source,
        "operation:good",
        json!([{"target": target("a.txt"), "before": blob_ref(b"A")}]),
        json!([{"target": target("a.txt"), "before": blob_ref(b"A"),
                "after": {"state": "file", "digest": sha256_digest(b"B")}}]),
        vec![b"A".to_vec()],
    );
    settle(
        &store,
        &source,
        "operation:lost",
        json!([{"target": target("b.txt"), "before": blob_ref(b"C")}]),
        json!([{"target": target("b.txt"), "before": blob_ref(b"C")}]),
        vec![b"C".to_vec()],
    );
    let (availability, entries) = avail(&service, &source, "turn:partial");
    assert_eq!(availability, "ready", "{entries:?}");
    let by_path = |path: &str| {
        entries
            .iter()
            .find(|entry| entry["target"]["normalized"] == path)
            .unwrap()
            .clone()
    };
    assert_eq!(by_path("a.txt")["status"], "committed");
    assert_eq!(by_path("b.txt")["status"], "unverified");
    assert!(
        by_path("b.txt").get("after").is_none(),
        "不可撤的那条要给出原因（unverified），不是被吞掉"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn the_expiry_boundary_is_read_as_expired_before_any_cleanup_runs() {
    let root = root("read-time");
    let store = open_store(&root);
    let service = RewindService(store.clone());
    let source = identity(SESSION, "turn:old");
    store.record_turn_start(&source, "turn:old", None).unwrap();
    store
        .record_turn_terminal("turn:old", "completed", "event:t")
        .unwrap();
    settle(
        &store,
        &source,
        "operation:write",
        json!([{"target": target("note.txt"), "before": blob_ref(b"A")}]),
        json!([{"target": target("note.txt"), "before": blob_ref(b"A"),
                "after": {"state": "file", "digest": sha256_digest(b"B")}}]),
        vec![b"A".to_vec()],
    );
    let facts = store.rewind_facts(&source, "turn:old").unwrap();
    let boundary = facts.eligible_at().unwrap() + RETENTION_SECONDS as u128 * 1000;

    // 到期前一毫秒：可撤。
    let answer = service
        .availability_at(&source, "turn:old", boundary - 1)
        .unwrap();
    assert_eq!(answer.availability, "ready");

    // 到点之后、物理清理之前：读也必须说 expired，且 entries 为空。
    let answer = service
        .availability_at(&source, "turn:old", boundary)
        .unwrap();
    assert_eq!(answer.availability, "expired");
    assert!(
        answer.entries.is_empty(),
        "过期不给条目，免得界面照旧摆撤回复选框"
    );

    // 断言这不是"行被藏起来"：行还在，物理清理还没发生。
    assert_eq!(store.rewind_read(&source, "turn:old").unwrap().len(), 1);
    let _ = std::fs::remove_dir_all(&root);
}

fn harness_with(root: &std::path::Path) -> Harness {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = PROFILE.to_string();
    config.instance_id = INSTANCE.to_string();
    config.instance_epoch = 1;
    config.limits.retention_seconds = RETENTION_SECONDS;
    Harness::open(config)
        .expect("open the harness")
        .with_workflow(ApprovalPolicy::Allow)
}

#[test]
fn a_reclaimed_turn_reads_as_expired_through_the_product_surface() {
    let root = root("harness");
    let harness = harness_with(&root);
    let store = harness.store().clone();
    let source = identity(SESSION, "turn:gone");
    let file = root.join("workspace").join("note.txt");
    std::fs::write(&file, b"B").unwrap();
    store.record_turn_start(&source, "turn:gone", None).unwrap();
    store
        .record_turn_terminal("turn:gone", "completed", "event:t")
        .unwrap();
    settle(
        &store,
        &source,
        "operation:write",
        json!([{"target": target(&pet_kernel::paths::display_path(&file)),
                "before": blob_ref(b"A")}]),
        json!([{"target": target(&pet_kernel::paths::display_path(&file)),
                "before": blob_ref(b"A"),
                "after": {"state": "file", "digest": sha256_digest(b"B")}}]),
        vec![b"A".to_vec()],
    );
    let service = RewindService(store.clone());
    let readable = service.entries(&source, "turn:gone").unwrap();
    let stale_revision = payload_digest(&json!(readable)).unwrap();

    let facts = store.rewind_facts(&source, "turn:gone").unwrap();
    let boundary = facts.eligible_at().unwrap() + RETENTION_SECONDS as u128 * 1000;
    assert_eq!(
        store.rewind_reclaim_at(boundary).unwrap().reclaimed_turns,
        1
    );

    let read = harness.rewind_read(&source, "turn:gone").unwrap();
    assert_eq!(read["availability"], "expired");
    assert_eq!(read["entries"], json!([]));

    // 旧卡（旧 revision）发新 mutation：明确过期，目标字节不变，不产生恢复轮。
    let before_bytes = std::fs::read(&file).unwrap();
    let mutation = "mutation:rewind-expired";
    let fault = harness
        .rewind_restore(
            &source,
            &json!({
                "sourceTurnId": "turn:gone",
                "mutationId": mutation,
                "expectedRevision": stale_revision,
            }),
        )
        .expect_err("expired copy must be refused");
    assert_eq!(fault.code, pet_rpc::RpcCode::InvalidParams, "{fault:?}");
    assert_eq!(
        fault.data.as_ref().and_then(|data| data["reason"].as_str()),
        Some("rewind_expired"),
        "结构化原因，产品按它显示同一句话：{fault:?}"
    );
    assert_eq!(
        std::fs::read(&file).unwrap(),
        before_bytes,
        "拒绝不得动目标"
    );
    assert!(
        harness.running_turn(SESSION, BRANCH).is_none(),
        "过期拒绝不启动恢复轮"
    );

    // 换一个"看起来对"的 revision 也不能绕过：判定是过期，不是 revision 不匹配。
    let current = harness.rewind_read(&source, "turn:gone").unwrap();
    let fault = harness
        .rewind_restore(
            &source,
            &json!({
                "sourceTurnId": "turn:gone",
                "mutationId": "mutation:rewind-expired-2",
                "expectedRevision": current["revision"],
            }),
        )
        .expect_err("expired copy must be refused whatever the revision says");
    assert_eq!(
        fault.data.as_ref().and_then(|data| data["reason"].as_str()),
        Some("rewind_expired")
    );
    assert_eq!(std::fs::read(&file).unwrap(), before_bytes);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn another_session_reads_no_record_rather_than_the_expiry_marker() {
    let root = root("scope");
    let harness = harness_with(&root);
    let store = harness.store().clone();
    let source = identity(SESSION, "turn:gone");
    store.record_turn_start(&source, "turn:gone", None).unwrap();
    store
        .record_turn_terminal("turn:gone", "completed", "event:t")
        .unwrap();
    settle(
        &store,
        &source,
        "operation:write",
        json!([{"target": target("note.txt"), "before": blob_ref(b"A")}]),
        json!([{"target": target("note.txt"), "before": blob_ref(b"A"),
                "after": {"state": "file", "digest": sha256_digest(b"B")}}]),
        vec![b"A".to_vec()],
    );
    let facts = store.rewind_facts(&source, "turn:gone").unwrap();
    let boundary = facts.eligible_at().unwrap() + RETENTION_SECONDS as u128 * 1000;
    assert_eq!(
        store.rewind_reclaim_at(boundary).unwrap().reclaimed_turns,
        1
    );

    let elsewhere = identity("session:elsewhere", "turn:gone");
    let read = harness.rewind_read(&elsewhere, "turn:gone").unwrap();
    assert_eq!(read["availability"], "no_record", "{read}");
    assert_eq!(read["entries"], json!([]));
    let _ = std::fs::remove_dir_all(&root);
}
