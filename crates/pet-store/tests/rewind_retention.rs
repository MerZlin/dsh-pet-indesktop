//! 撤销副本的保留期回收：只回收**完整的一轮**，期限用 `retentionSeconds` 的时间值。
//!
//! 这一组的判据全部做成可机器检查的断言，并且用**注入的时钟**（`*_at(now)`）把边界钉在
//! `now >= eligible_at + retentionSeconds` 上，不等七天、不改系统时钟：
//!
//! * 到期前一毫秒：行还在、blob 还能读；
//! * 到点：行没了、独占 blob 真被删、共享 blob 仍可读、tombstone 落在 turn 元数据上；
//! * 重启：不再复活旧条目，待收 blob 由下一次清理收尾；
//! * 未终态 / 有未结算写入 / 有未决发布记录 / 被恢复占用：**逐字保持**，一行不删。
//!
//! 共享/独占 blob 的判断不靠"我们觉得"，靠 `Store::blob_is_referenced` 与文件是否还在。

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::OperationState;
use pet_kernel::time::{now_epoch_millis, parse_rfc3339_millis};
use pet_kernel::Identity;
use pet_store::{Store, StoreOptions};
use serde_json::{json, Value};

const PROFILE: &str = "profile:test";
const INSTANCE: &str = "instance:test";
const RETENTION_SECONDS: u64 = 604_800;

fn root(tag: &str) -> std::path::PathBuf {
    let path = std::env::temp_dir().join(format!(
        "pet-rewind-retention-{tag}-{}-{}",
        std::process::id(),
        now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&path);
    std::fs::create_dir_all(&path).unwrap();
    path
}

fn open(path: &std::path::Path) -> Store {
    Store::open(
        StoreOptions::new(path, PROFILE, INSTANCE, 1).with_retention(
            pet_store::RetentionPolicy::from_limits(100_000, RETENTION_SECONDS),
        ),
    )
    .unwrap()
}

fn identity(session: &str, turn: &str) -> Identity {
    let mut identity = Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:default",
        session,
        "branch:main",
    );
    identity.turn_id = Some(turn.to_string());
    identity
}

/// 一轮的终态与时间：先记开始，再记终态。
fn seed_turn(store: &Store, identity: &Identity, turn: &str) {
    store.record_turn_start(identity, turn, None).unwrap();
    store
        .record_turn_terminal(turn, "completed", &format!("event:terminal-{turn}"))
        .unwrap();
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

/// `fs.write` 形状的一行：改前 A、改后 B、已结算。
fn seed_settled_write(
    store: &Store,
    identity: &Identity,
    operation: &str,
    path: &str,
    before: &[u8],
    after: &[u8],
) {
    let mut row = identity.clone();
    row.operation_id = Some(operation.to_string());
    let prepared = json!({
        "identity": row,
        "status": "prepared",
        "entries": [{"target": target(path), "before": blob_ref(before)}],
    });
    store
        .rewind_prepare(row.clone(), prepared, vec![before.to_vec()])
        .unwrap();
    let settled = json!({
        "identity": row,
        "status": "settled",
        "entries": [{
            "target": target(path),
            "before": blob_ref(before),
            "after": {"state": "file", "digest": sha256_digest(after)},
        }],
    });
    store.rewind_save(row, settled, false).unwrap();
}

/// 一行"越过发布但没有可信改后凭据"的记录（W3 形状）。
fn seed_undecided_write(store: &Store, identity: &Identity, operation: &str, path: &str) {
    let mut row = identity.clone();
    row.operation_id = Some(operation.to_string());
    let prepared = json!({
        "identity": row,
        "status": "prepared",
        "entries": [{"target": target(path), "before": blob_ref(b"old")}],
    });
    store
        .rewind_prepare(row.clone(), prepared, vec![b"old".to_vec()])
        .unwrap();
    let settled = json!({
        "identity": row,
        "status": "settled",
        "entries": [{"target": target(path), "before": blob_ref(b"old")}],
    });
    store.rewind_save(row, settled, false).unwrap();
}

fn blob_exists(store: &Store, digest: &str) -> bool {
    store.get_blob(digest).is_ok()
}

#[test]
fn a_complete_turn_is_readable_until_the_exact_boundary_then_reclaimed_with_its_exclusive_blob() {
    let root = root("boundary");
    let store = open(&root);
    let source = identity("session:one", "turn:old");
    seed_turn(&store, &source, "turn:old");
    seed_settled_write(
        &store,
        &source,
        "operation:write",
        "note.txt",
        b"before A",
        b"after B",
    );
    let before = sha256_digest(b"before A");
    assert!(blob_exists(&store, &before), "改前副本必须是真文件");

    let facts = store.rewind_facts(&source, "turn:old").unwrap();
    let eligible = facts.eligible_at().expect("一轮完整终态有资格到期");
    let boundary = eligible + RETENTION_SECONDS as u128 * 1000;

    // 到期前最后一毫秒：还能读，一行都不许动。
    let early = store.rewind_reclaim_at(boundary - 1).unwrap();
    assert_eq!(early.reclaimed_turns, 0, "还没到点就回收了：{early:?}");
    let facts = store.rewind_facts(&source, "turn:old").unwrap();
    assert_eq!(facts.rows.len(), 1, "未到期的一轮必须原样保留");
    assert!(facts.reclaimed_at.is_none());
    assert!(blob_exists(&store, &before));

    // 恰好在边界上：回收。
    let due = store.rewind_reclaim_at(boundary).unwrap();
    assert_eq!(due.reclaimed_turns, 1, "{due:?}");
    assert_eq!(due.reclaimed_rows, 1, "{due:?}");
    let facts = store.rewind_facts(&source, "turn:old").unwrap();
    assert!(facts.rows.is_empty(), "回收之后该轮的 rewind 行必须全删");
    assert!(
        facts.reclaimed_at.is_some(),
        "轻量到期标记落在 turn 元数据上"
    );
    assert!(
        !blob_exists(&store, &before),
        "独占的改前 blob 必须真的从盘上删掉"
    );

    // 重启：行不复活、标记还在、blob 不会自己回来。
    drop(store);
    let reopened = open(&root);
    let facts = reopened.rewind_facts(&source, "turn:old").unwrap();
    assert!(facts.rows.is_empty(), "重启不得复活已回收的条目");
    assert!(facts.reclaimed_at.is_some(), "过期标记是持久的");
    assert!(!blob_exists(&reopened, &before));
    // 再跑一遍是幂等的：没有第二轮可回收。
    assert_eq!(
        reopened
            .rewind_reclaim_at(boundary)
            .unwrap()
            .reclaimed_turns,
        0
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_shared_blob_survives_the_reclamation_of_one_of_its_turns() {
    let root = root("shared");
    let store = open(&root);
    let first = identity("session:one", "turn:first");
    let second = identity("session:one", "turn:second");
    seed_turn(&store, &first, "turn:first");
    seed_turn(&store, &second, "turn:second");
    // 两轮改前内容一样：blob 是共享的。
    seed_settled_write(
        &store,
        &first,
        "operation:first",
        "note.txt",
        b"same A",
        b"B1",
    );
    seed_settled_write(
        &store,
        &second,
        "operation:second",
        "note.txt",
        b"same A",
        b"B2",
    );
    let shared = sha256_digest(b"same A");

    let facts = store.rewind_facts(&first, "turn:first").unwrap();
    let boundary = facts.eligible_at().unwrap() + RETENTION_SECONDS as u128 * 1000;
    let outcome = store.rewind_reclaim_at(boundary).unwrap();

    assert_eq!(outcome.reclaimed_turns, 1, "{outcome:?}");
    assert!(
        store
            .rewind_facts(&first, "turn:first")
            .unwrap()
            .rows
            .is_empty(),
        "被回收的那一轮行已删"
    );
    let survivor = store.rewind_facts(&second, "turn:second").unwrap();
    assert_eq!(survivor.rows.len(), 1, "另一轮仍在保留期内，行不许动");
    assert!(
        blob_exists(&store, &shared),
        "还有存活记录引用它，共享 blob 不许删"
    );
    assert!(store.blob_is_referenced(PROFILE, &shared).unwrap());
    // 两个候选都被"保留"：共享的改前 blob 还能被读到，改后摘要本机从未落盘（不存在
    // 也算保留，绝不把"不存在"当成"删掉了"）。
    assert_eq!(outcome.pruned_blobs, 0, "{outcome:?}");
    assert_eq!(outcome.kept_blobs, 2, "{outcome:?}");
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_turn_without_a_terminal_is_never_reclaimed() {
    let root = root("noterm");
    let store = open(&root);
    let source = identity("session:one", "turn:open");
    store.record_turn_start(&source, "turn:open", None).unwrap();
    seed_settled_write(&store, &source, "operation:write", "note.txt", b"A", b"B");
    let before = sha256_digest(b"A");
    assert!(store
        .rewind_facts(&source, "turn:open")
        .unwrap()
        .eligible_at()
        .is_none());

    let far_future = now_epoch_millis() + 400 * 24 * 60 * 60 * 1000;
    let outcome = store.rewind_reclaim_at(far_future).unwrap();
    assert_eq!(
        outcome.reclaimed_turns, 0,
        "非终态的一轮不许回收：{outcome:?}"
    );
    assert_eq!(
        store.rewind_facts(&source, "turn:open").unwrap().rows.len(),
        1
    );
    assert!(blob_exists(&store, &before), "非终态一轮的改前副本要留");

    // 结算之后（推进时钟）同一轮可以正常回收——证明阻挡的是"没终态"，不是别的东西。
    store
        .record_turn_terminal("turn:open", "completed", "event:terminal-open")
        .unwrap();
    let facts = store.rewind_facts(&source, "turn:open").unwrap();
    let boundary = facts.eligible_at().unwrap() + RETENTION_SECONDS as u128 * 1000;
    let outcome = store.rewind_reclaim_at(boundary).unwrap();
    assert_eq!(outcome.reclaimed_turns, 1, "{outcome:?}");
    assert!(!blob_exists(&store, &before));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_turn_with_an_open_operation_is_never_reclaimed() {
    let root = root("openop");
    let store = open(&root);
    let source = identity("session:one", "turn:busy");
    seed_turn(&store, &source, "turn:busy");
    seed_settled_write(&store, &source, "operation:write", "note.txt", b"A", b"B");
    let mut operation = source.clone();
    operation.operation_id = Some("operation:write".into());
    store
        .set_operation_state(&operation, "operation:write", OperationState::Started, None)
        .unwrap();
    let before = sha256_digest(b"A");
    assert!(
        store
            .rewind_facts(&source, "turn:busy")
            .unwrap()
            .eligible_at()
            .is_none(),
        "还有在执行的 operation 时没有到期时间"
    );
    let far_future = now_epoch_millis() + 400 * 24 * 60 * 60 * 1000;
    assert_eq!(
        store.rewind_reclaim_at(far_future).unwrap().reclaimed_turns,
        0
    );
    assert_eq!(
        store.rewind_facts(&source, "turn:busy").unwrap().rows.len(),
        1
    );
    assert!(blob_exists(&store, &before));

    // 收口之后再推进时钟，同一轮可以回收。
    store
        .set_operation_state(
            &operation,
            "operation:write",
            OperationState::Committed,
            None,
        )
        .unwrap();
    let facts = store.rewind_facts(&source, "turn:busy").unwrap();
    let boundary = facts.eligible_at().unwrap() + RETENTION_SECONDS as u128 * 1000;
    assert_eq!(
        store.rewind_reclaim_at(boundary).unwrap().reclaimed_turns,
        1
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_turn_a_restore_is_using_is_never_reclaimed() {
    let root = root("restore");
    let store = open(&root);
    let source = identity("session:one", "turn:source");
    seed_turn(&store, &source, "turn:source");
    seed_settled_write(&store, &source, "operation:write", "note.txt", b"A", b"B");
    let before = sha256_digest(b"A");
    // 同一分支上有一轮还没结束：那就是正在用这份副本的恢复轮。
    let restore = identity("session:one", "turn:restore");
    store
        .record_turn_start(&restore, "turn:restore", None)
        .unwrap();
    assert!(store
        .rewind_facts(&source, "turn:source")
        .unwrap()
        .eligible_at()
        .is_none());

    let far_future = now_epoch_millis() + 400 * 24 * 60 * 60 * 1000;
    assert_eq!(
        store.rewind_reclaim_at(far_future).unwrap().reclaimed_turns,
        0
    );
    assert_eq!(
        store
            .rewind_facts(&source, "turn:source")
            .unwrap()
            .rows
            .len(),
        1
    );
    assert!(blob_exists(&store, &before), "恢复正在用的副本不许删");

    // 恢复轮结算之后，源轮可以回收。
    store
        .record_turn_terminal("turn:restore", "completed", "event:terminal-restore")
        .unwrap();
    let facts = store.rewind_facts(&source, "turn:source").unwrap();
    let boundary = facts.eligible_at().unwrap() + RETENTION_SECONDS as u128 * 1000;
    assert_eq!(
        store.rewind_reclaim_at(boundary).unwrap().reclaimed_turns,
        1
    );
    assert!(!blob_exists(&store, &before));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_turn_with_an_undecided_publish_is_never_reclaimed_and_keeps_its_bytes() {
    let root = root("undecided");
    let store = open(&root);
    let source = identity("session:one", "turn:unknown");
    seed_turn(&store, &source, "turn:unknown");
    seed_undecided_write(&store, &source, "operation:write", "note.txt");
    let before = sha256_digest(b"old");
    assert!(
        store
            .rewind_facts(&source, "turn:unknown")
            .unwrap()
            .eligible_at()
            .is_none(),
        "越过发布却没有可信改后凭据的一轮不许有到期时间"
    );
    let far_future = now_epoch_millis() + 400 * 24 * 60 * 60 * 1000;
    let outcome = store.rewind_reclaim_at(far_future).unwrap();
    assert_eq!(outcome.reclaimed_turns, 0, "{outcome:?}");
    assert_eq!(
        store
            .rewind_facts(&source, "turn:unknown")
            .unwrap()
            .rows
            .len(),
        1
    );
    assert!(blob_exists(&store, &before), "未知结论的副本留着给人核对");
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn an_unsettled_row_blocks_reclamation_even_on_a_terminal_turn() {
    let root = root("unsettled");
    let store = open(&root);
    let source = identity("session:one", "turn:prepared");
    seed_turn(&store, &source, "turn:prepared");
    let mut row = source.clone();
    row.operation_id = Some("operation:write".into());
    store
        .rewind_prepare(
            row,
            json!({
                "status": "prepared",
                "entries": [{"target": target("note.txt"), "before": blob_ref(b"A")}],
            }),
            vec![b"A".to_vec()],
        )
        .unwrap();
    assert!(store
        .rewind_facts(&source, "turn:prepared")
        .unwrap()
        .eligible_at()
        .is_none());
    let far_future = now_epoch_millis() + 400 * 24 * 60 * 60 * 1000;
    assert_eq!(
        store.rewind_reclaim_at(far_future).unwrap().reclaimed_turns,
        0
    );
    assert!(blob_exists(&store, &sha256_digest(b"A")));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_reclaimed_turn_is_invisible_from_another_session() {
    let root = root("scope");
    let store = open(&root);
    let source = identity("session:one", "turn:old");
    seed_turn(&store, &source, "turn:old");
    seed_settled_write(&store, &source, "operation:write", "note.txt", b"A", b"B");
    let facts = store.rewind_facts(&source, "turn:old").unwrap();
    let boundary = facts.eligible_at().unwrap() + RETENTION_SECONDS as u128 * 1000;
    assert_eq!(
        store.rewind_reclaim_at(boundary).unwrap().reclaimed_turns,
        1
    );

    let other = identity("session:other", "turn:old");
    let facts = store.rewind_facts(&other, "turn:old").unwrap();
    assert!(!facts.turn_found, "别的会话看不到这一轮的 turn 行");
    assert!(facts.reclaimed_at.is_none(), "过期标记不得跨会话泄露");
    assert!(facts.rows.is_empty());
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_committed_reclamation_finishes_its_pending_blob_collection_after_a_restart() {
    let root = root("resume");
    let store = open(&root);
    let source = identity("session:one", "turn:old");
    seed_turn(&store, &source, "turn:old");
    seed_settled_write(&store, &source, "operation:write", "note.txt", b"A", b"B");
    let before = sha256_digest(b"A");
    let facts = store.rewind_facts(&source, "turn:old").unwrap();
    let boundary = facts.eligible_at().unwrap() + RETENTION_SECONDS as u128 * 1000;

    // 只提交事务，不删字节：这就是"事务提交后、物理删除前被杀"的那个窗口。
    let committed = store.rewind_reclaim_commit_at(boundary).unwrap();
    assert_eq!(committed.reclaimed_turns, 1, "{committed:?}");
    assert!(
        blob_exists(&store, &before),
        "这一阶段字节还在盘上（写窗口的定义）"
    );
    assert!(
        !store.rewind_pending_blobs().unwrap().is_empty(),
        "待收的 blob 摘要必须持久登记，否则重启就丢了"
    );

    // 重启：待收名单还在，下一次清理把字节收掉。
    drop(store);
    let reopened = open(&root);
    assert!(!reopened.rewind_pending_blobs().unwrap().is_empty());
    let (pruned, _kept) = reopened.rewind_collect_pending_blobs().unwrap();
    assert!(pruned >= 1, "重启后的收尾删掉了待收的字节");
    assert!(!blob_exists(&reopened, &before));
    assert!(reopened.rewind_pending_blobs().unwrap().is_empty());
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn the_reclaim_marker_carries_no_path_body_or_pre_image_digest() {
    let root = root("marker");
    let store = open(&root);
    let source = identity("session:one", "turn:old");
    seed_turn(&store, &source, "turn:old");
    seed_settled_write(
        &store,
        &source,
        "operation:write",
        "secret-note.txt",
        b"secret A",
        b"B",
    );
    let facts = store.rewind_facts(&source, "turn:old").unwrap();
    let boundary = facts.eligible_at().unwrap() + RETENTION_SECONDS as u128 * 1000;
    store.rewind_reclaim_at(boundary).unwrap();

    let marker = store
        .rewind_facts(&source, "turn:old")
        .unwrap()
        .reclaimed_at
        .unwrap();
    assert!(
        parse_rfc3339_millis(&marker).is_some(),
        "标记是一个时间戳，不是路径或摘要：{marker}"
    );
    assert!(!marker.contains("secret"));
    assert!(!marker.contains("sha256:"));
    let _ = std::fs::remove_dir_all(&root);
}
