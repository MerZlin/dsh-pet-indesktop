//! L2 §2: a multi-file merge settles **per file**, not per batch.
//!
//! The rule: a batch that dies on its third file must still be undoable for the first two.
//! That cannot be achieved by one `settle` after the tool returns, because until it runs the
//! credentials for the files already published exist only in this process's memory — which is
//! exactly what a kill takes away. So the merge writes each credential to the ledger as it
//! publishes that file (`rewind_service::record_after_path`), and the surviving rows are what
//! a restart reads.
//!
//! This file pins the ledger half, which is where the lie would be: a turn whose first two
//! files are settled must read `ready` with per-file facts, and the file the batch never
//! reached must read as having **no** credential rather than a guessed one.

use std::path::PathBuf;

use pet_harness::rewind_service::{record_after_path, RewindService, READY};
use pet_kernel::canonical::sha256_digest;
use pet_kernel::Identity;
use pet_store::{Store, StoreOptions};
use serde_json::{json, Value};

fn scratch(tag: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-l2-merge-settle-{tag}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("scratch dir");
    root
}

fn identity() -> Identity {
    Identity::new(
        "profile:test",
        "instance:merge-settle",
        1,
        "backend:local-harness",
        "session:merge",
        "branch:main",
    )
    .with_turn("turn:t1")
}

fn open_store(root: &std::path::Path) -> Store {
    Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:merge-settle",
        1,
    ))
    .expect("store opens")
}

fn target(path: &str) -> Value {
    json!({"normalized": path, "versionState": "present"})
}

/// Prepares one rewind document covering every path the merge will touch, the way
/// `task.merge` prepares the whole plan before the first byte is written.
fn prepare_merge(store: &Store, id: &Identity, paths: &[&str]) {
    let mut row = id.clone();
    row.operation_id = Some("op:merge".to_string());
    let entries: Vec<Value> = paths
        .iter()
        .map(|path| json!({"target": target(path), "status": "prepared"}))
        .collect();
    store
        .rewind_prepare(
            row.clone(),
            json!({"identity": row, "status": "prepared", "entries": entries}),
            Vec::new(),
        )
        .expect("prepare");
}

fn operation_identity(operation: &str) -> Identity {
    let mut id = identity();
    id.operation_id = Some(operation.to_string());
    id
}

/// Prepares one operation's document with its own identity (the operation selector).
fn prepare_for(store: &Store, identity: &Identity, paths: &[&str]) {
    let entries: Vec<Value> = paths
        .iter()
        .map(|path| json!({"target": target(path), "status": "prepared"}))
        .collect();
    store
        .rewind_prepare(
            identity.clone(),
            json!({"identity": identity, "status": "prepared", "entries": entries}),
            Vec::new(),
        )
        .expect("prepare");
}

fn document_for(store: &Store, identity: &Identity, turn: &str, operation: &str) -> Value {
    store
        .rewind_read(identity, turn)
        .expect("rewind read")
        .into_iter()
        .find(|document| document["identity"]["operationId"] == json!(operation))
        .unwrap_or_else(|| panic!("no document for {operation}"))
}

fn entry_of(document: &Value, path: &str) -> Value {
    document["entries"]
        .as_array()
        .expect("entries")
        .iter()
        .find(|entry| entry["target"]["normalized"] == json!(path))
        .unwrap_or_else(|| panic!("no entry for {path} in {document}"))
        .clone()
}

fn entry_for(answer: &pet_harness::rewind_service::Availability, path: &str) -> Value {
    answer
        .entries
        .iter()
        .find(|entry| entry["target"]["normalized"] == json!(path))
        .cloned()
        .unwrap_or_else(|| panic!("no entry for {path}: {:?}", answer.entries))
}

/// Two of three files settled, then the process dies: the first two stay undoable and the
/// third says nothing rather than guessing.
#[test]
fn the_files_already_published_stay_undoable_when_the_batch_dies() {
    let root = scratch("partial");
    let store = open_store(&root);
    let id = identity();
    store
        .record_turn_start(&id, "turn:t1", None)
        .expect("turn start");
    prepare_merge(&store, &id, &["a.txt", "b.txt", "c.txt"]);

    // The merge publishes two files and records each credential as it goes…
    record_after_path(
        &store,
        &id,
        "turn:t1",
        "a.txt",
        Some(sha256_digest(b"alpha")),
    )
    .expect("a");
    record_after_path(
        &store,
        &id,
        "turn:t1",
        "b.txt",
        Some(sha256_digest(b"beta")),
    )
    .expect("b");
    // …and then the process is killed before it reaches `c.txt`, which is why the turn ends
    // `failed` rather than `completed`.
    store
        .record_turn_terminal("turn:t1", "failed", "event:t1")
        .expect("terminal");

    let service = RewindService(store.clone());
    let answer = service.availability(&id, "turn:t1").expect("availability");

    assert_eq!(
        answer.availability, READY,
        "a turn with two settled files is restorable, and the third carries its own reason"
    );
    assert_eq!(
        entry_for(&answer, "a.txt")["after"]["digest"],
        json!(sha256_digest(b"alpha")),
        "the first file's credential survived the kill, which is the whole point"
    );
    assert_eq!(
        entry_for(&answer, "b.txt")["after"]["digest"],
        json!(sha256_digest(b"beta")),
        "and so did the second's"
    );
    let never_reached = entry_for(&answer, "c.txt");
    assert!(
        never_reached.get("after").is_none(),
        "the file the batch never reached must have no credential; inventing one from the \
         current bytes would claim `c.txt` holds what this operation wrote: {never_reached}"
    );

    let _ = std::fs::remove_dir_all(&root);
}

/// A deletion settles the same way, with `absent` instead of a digest.
#[test]
fn a_deleted_file_records_absence_not_a_digest() {
    let root = scratch("deleted");
    let store = open_store(&root);
    let id = identity();
    prepare_merge(&store, &id, &["gone.txt"]);

    record_after_path(&store, &id, "turn:t1", "gone.txt", None).expect("record");

    let service = RewindService(store.clone());
    let answer = service.availability(&id, "turn:t1").expect("availability");
    let entry = entry_for(&answer, "gone.txt");
    assert_eq!(
        entry["after"]["state"],
        json!("absent"),
        "a delete's after-state is `absent`; a digest here would name bytes that no longer exist"
    );

    let _ = std::fs::remove_dir_all(&root);
}

/// Recording a path that the prepared document does not name is an explicit error, not a silent
/// success: a missing target means the credential would otherwise be dropped.
#[test]
fn an_unprepared_path_is_an_explicit_error() {
    let root = scratch("unprepared");
    let store = open_store(&root);
    let id = identity();
    prepare_merge(&store, &id, &["known.txt"]);

    let error = record_after_path(
        &store,
        &id,
        "turn:t1",
        "stranger.txt",
        Some(sha256_digest(b"x")),
    )
    .expect_err("a path absent from the prepared document must be refused");

    assert!(
        error.contains("stranger.txt"),
        "the error names the missing target: {error}"
    );
    let documents = store.rewind_read(&id, "turn:t1").expect("documents");
    assert!(
        documents.iter().all(|document| {
            document["entries"].as_array().is_some_and(|entries| {
                entries
                    .iter()
                    .all(|entry| entry["target"]["normalized"] != json!("stranger.txt"))
            })
        }),
        "no credential may be invented for an unprepared path: {documents:?}"
    );

    let _ = std::fs::remove_dir_all(&root);
}

/// The same turn can have two operations that prepared the same path. Selection is by
/// `(operationId, path)`, the whole document keeps its other prepared entries, and a path only
/// prepared by another operation is refused instead of cross-writing that document.
#[test]
fn two_operations_reusing_a_path_keep_their_own_documents_intact() {
    let root = scratch("two-ops");
    let store = open_store(&root);
    let op_one = operation_identity("operation:one");
    let op_two = operation_identity("operation:two");
    store
        .record_turn_start(&op_one, "turn:t1", None)
        .expect("turn start");
    prepare_for(&store, &op_one, &["x.txt", "y.txt"]);
    prepare_for(&store, &op_two, &["x.txt", "z.txt"]);

    let one_x = sha256_digest(b"one-x");
    let two_x = sha256_digest(b"two-x");
    record_after_path(&store, &op_one, "turn:t1", "x.txt", Some(one_x.clone()))
        .expect("operation one records x");
    let docs = store.rewind_read(&op_one, "turn:t1").expect("documents");
    let one = docs
        .iter()
        .find(|doc| doc["identity"]["operationId"] == json!("operation:one"))
        .expect("operation one document");
    let two = docs
        .iter()
        .find(|doc| doc["identity"]["operationId"] == json!("operation:two"))
        .expect("operation two document");
    assert_eq!(
        entry_of(one, "x.txt")["after"]["digest"],
        json!(one_x),
        "operation one's x gets its credential: {one}"
    );
    assert!(
        entry_of(one, "y.txt").get("after").is_none(),
        "operation one's other prepared path survives untouched: {one}"
    );
    assert!(
        entry_of(two, "x.txt").get("after").is_none(),
        "operation two's duplicate x must not be touched by operation one: {two}"
    );
    assert!(
        entry_of(two, "z.txt").get("after").is_none(),
        "operation two's other path is untouched: {two}"
    );

    let error = record_after_path(
        &store,
        &op_one,
        "turn:t1",
        "z.txt",
        Some(sha256_digest(b"wrong-op-z")),
    )
    .expect_err("operation one may not record operation two's path");
    assert!(
        error.contains("z.txt") && error.contains("operation:one"),
        "the refusal names the target and operation: {error}"
    );
    let missing_document = operation_identity("operation:missing");
    let error = record_after_path(
        &store,
        &missing_document,
        "turn:t1",
        "x.txt",
        Some(sha256_digest(b"missing-op")),
    )
    .expect_err("an operation with no prepared document is an explicit error");
    assert!(
        error.contains("operation:missing") && error.contains("no prepared document"),
        "{error}"
    );
    let docs = store.rewind_read(&op_one, "turn:t1").expect("documents");
    let one = docs
        .iter()
        .find(|doc| doc["identity"]["operationId"] == json!("operation:one"))
        .expect("operation one document");
    let two = docs
        .iter()
        .find(|doc| doc["identity"]["operationId"] == json!("operation:two"))
        .expect("operation two document");
    assert!(entry_of(one, "y.txt").get("after").is_none(), "{one}");
    assert!(entry_of(two, "z.txt").get("after").is_none(), "{two}");

    record_after_path(&store, &op_two, "turn:t1", "x.txt", Some(two_x.clone()))
        .expect("operation two records x");
    let docs = store.rewind_read(&op_one, "turn:t1").expect("documents");
    let one = docs
        .iter()
        .find(|doc| doc["identity"]["operationId"] == json!("operation:one"))
        .expect("operation one document");
    let two = docs
        .iter()
        .find(|doc| doc["identity"]["operationId"] == json!("operation:two"))
        .expect("operation two document");
    assert_eq!(
        entry_of(one, "x.txt")["after"]["digest"],
        json!(one_x),
        "operation one's x credential is not overwritten by operation two: {one}"
    );
    assert!(entry_of(one, "y.txt").get("after").is_none(), "{one}");
    assert_eq!(
        entry_of(two, "x.txt")["after"]["digest"],
        json!(two_x),
        "operation two's x got its own credential: {two}"
    );
    assert!(entry_of(two, "z.txt").get("after").is_none(), "{two}");

    let _ = std::fs::remove_dir_all(&root);
}

/// A store restart keeps both operations' documents and both prepared paths (x/y) complete:
/// recording one path after reopen must not drop the already recorded sibling path or touch a
/// duplicate path in another operation.
#[test]
fn recording_two_paths_across_a_restart_keeps_the_whole_document() {
    let root = scratch("restart-docs");
    let op_one = operation_identity("operation:one");
    let op_two = operation_identity("operation:two");
    let one_x = sha256_digest(b"one-x");
    let two_y = sha256_digest(b"two-y");
    let one_y = sha256_digest(b"one-y");
    let two_z = sha256_digest(b"two-z");
    {
        let store = open_store(&root);
        store
            .record_turn_start(&op_one, "turn:t1", None)
            .expect("turn start");
        prepare_for(&store, &op_one, &["x.txt", "y.txt"]);
        prepare_for(&store, &op_two, &["y.txt", "z.txt"]);
        record_after_path(&store, &op_one, "turn:t1", "x.txt", Some(one_x.clone()))
            .expect("one x before restart");
        record_after_path(&store, &op_two, "turn:t1", "y.txt", Some(two_y.clone()))
            .expect("two y before restart");
    }
    // Restart: reopen the store and continue the same turn's prepared documents.
    let store = open_store(&root);
    record_after_path(&store, &op_one, "turn:t1", "y.txt", Some(one_y.clone()))
        .expect("one y after restart");
    record_after_path(&store, &op_two, "turn:t1", "z.txt", Some(two_z.clone()))
        .expect("two z after restart");
    let one = document_for(&store, &op_one, "turn:t1", "operation:one");
    let two = document_for(&store, &op_two, "turn:t1", "operation:two");
    assert_eq!(
        entry_of(&one, "x.txt")["after"]["digest"],
        json!(one_x),
        "{one}"
    );
    assert_eq!(
        entry_of(&one, "y.txt")["after"]["digest"],
        json!(one_y),
        "{one}"
    );
    assert_eq!(
        one["entries"].as_array().map(Vec::len),
        Some(2),
        "x/y document stays complete across the restart: {one}"
    );
    assert_eq!(
        entry_of(&two, "y.txt")["after"]["digest"],
        json!(two_y),
        "{two}"
    );
    assert_eq!(
        entry_of(&two, "z.txt")["after"]["digest"],
        json!(two_z),
        "{two}"
    );
    assert_eq!(
        two["entries"].as_array().map(Vec::len),
        Some(2),
        "the other operation keeps its duplicate y and z intact: {two}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// Recording the same path twice is idempotent — a retried publish does not fork the ledger.
#[test]
fn recording_the_same_path_twice_keeps_one_credential() {
    let root = scratch("twice");
    let store = open_store(&root);
    let id = identity();
    prepare_merge(&store, &id, &["a.txt"]);

    let digest = sha256_digest(b"alpha");
    record_after_path(&store, &id, "turn:t1", "a.txt", Some(digest.clone())).expect("first");
    record_after_path(&store, &id, "turn:t1", "a.txt", Some(digest.clone())).expect("second");

    let service = RewindService(store.clone());
    let answer = service.availability(&id, "turn:t1").expect("availability");
    assert_eq!(
        entry_for(&answer, "a.txt")["after"]["digest"],
        json!(digest)
    );

    let _ = std::fs::remove_dir_all(&root);
}
