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

/// Recording a path that no prepared document names is a no-op, not a new credential.
#[test]
fn an_unprepared_path_is_left_alone() {
    let root = scratch("unprepared");
    let store = open_store(&root);
    let id = identity();
    prepare_merge(&store, &id, &["known.txt"]);

    record_after_path(
        &store,
        &id,
        "turn:t1",
        "stranger.txt",
        Some(sha256_digest(b"x")),
    )
    .expect("no-op");

    let service = RewindService(store.clone());
    let answer = service.availability(&id, "turn:t1").expect("availability");
    assert!(
        answer
            .entries
            .iter()
            .all(|entry| entry["target"]["normalized"] != json!("stranger.txt")),
        "a credential for an operation nobody prepared would be a fact about a write that was \
         never authorised: {:?}",
        answer.entries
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
