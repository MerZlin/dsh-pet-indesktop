//! L1 §16.6, the durable half: a retain is a record, and a live log is pageable bytes.
//!
//! `crates/pet-tools/tests/l1_background_retain.rs` proves the lifecycle against a fake log and a
//! fake blob store. This file proves the two facts that only the real store can answer:
//!
//! * the retain/stop decisions land as durable events **before** the receipt that reports them,
//!   and the receipt's `userActionEventRef` is the id of the event that was written;
//! * a log past the 1 MiB preview reassembles byte for byte from its chunk references, read
//!   through the same scoped reader `blob.read` uses (`read_referenced_blob`) — so the bytes are
//!   referenced, retention cannot collect them out from under the view, and the preview is never
//!   mistaken for the log.
#![cfg(windows)]

use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_kernel::event::Outcome;
use pet_kernel::ports::{Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};
use pet_store::{ReferencedBlob, Store, StoreOptions};
use pet_tools::background::{
    BackgroundProcesses, ExecStart, BACKGROUND_CAPTURE_BYTES, BACKGROUND_LOG_CHUNK_BYTES,
};

fn temp_root(label: &str) -> std::path::PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-l1-store-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn identity(turn: &str) -> Identity {
    Identity::new(
        "profile:l1",
        "instance:l1",
        1,
        "backend:local-harness",
        "session:l1",
        "branch:l1",
    )
    .with_turn(turn)
    .with_operation("operation:l1")
}

fn ctx(root: &std::path::Path, turn: &str) -> ToolContext {
    ToolContext {
        identity: identity(turn),
        workspace_root: root.join("workspace"),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

fn registry(store: &Store) -> Arc<BackgroundProcesses> {
    let processes = Arc::new(BackgroundProcesses::new());
    processes.set_output_blob(Arc::new(pet_harness::output_blob::StoreOutputBlob(
        store.clone(),
    )));
    processes.set_retention_log(Arc::new(pet_harness::StoreRetentionLog::new(store.clone())));
    processes
}

/// Every background-retention record this store holds, newest last.
fn retention_records(store: &Store) -> Vec<Value> {
    let envelopes = store
        .read_all_events("session:l1", "branch:l1")
        .expect("the branch is readable");
    envelopes
        .into_iter()
        .filter(|envelope| envelope.payload["kind"] == json!("background_retention"))
        .map(|envelope| {
            let mut payload = envelope.payload.clone();
            payload["eventId"] = json!(envelope.event_id);
            payload
        })
        .collect()
}

#[test]
fn a_retain_is_durable_before_the_receipt_and_names_its_own_record() {
    let root = temp_root("retain");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:l1",
        "instance:l1",
        1,
    ))
    .expect("store opens");
    let processes = registry(&store);
    let start = ExecStart::new(Arc::clone(&processes));
    let ctx = ctx(&root, "turn:l1-a");
    let prepared = start
        .prepare(
            &json!({"program": "ping", "args": ["-n", "60", "127.0.0.1"], "keepAlive": "request"}),
            &ctx,
        )
        .expect("prepare");
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .expect("runtime");
    let execution = runtime.block_on(start.execute(&prepared, ctx.clone(), CancelToken::new()));
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let task_id = execution.details.expect("details")["taskId"]
        .as_str()
        .expect("taskId")
        .to_string();

    let retained = processes
        .retain(&task_id, &ctx.identity, Some(1))
        .expect("retain");
    assert_eq!(retained.revision, 2);

    // The record exists, and the receipt names it: a retain whose record nobody can find would
    // be a promise about a restart that nothing backs.
    let rows = retention_records(&store);
    assert_eq!(rows.len(), 1, "one decision, one record: {rows:?}");
    assert_eq!(
        Some(rows[0]["eventId"].as_str().expect("event id")),
        retained.user_action_event.as_deref(),
        "the receipt references the record that was written"
    );
    assert_eq!(rows[0]["action"], "retain");
    assert_eq!(rows[0]["ownerScope"], "session");
    assert_eq!(rows[0]["previousOwnerScope"], "turn");
    assert_eq!(rows[0]["ownerSessionId"], "session:l1");
    assert_eq!(rows[0]["ownerTurnId"], "turn:l1-a");
    assert_eq!(rows[0]["revision"], 2);
    assert_eq!(rows[0]["deadlineScope"], "session_end");
    assert_eq!(rows[0]["deadlineAt"], Value::Null);
    assert_eq!(rows[0]["stillRunning"], true);
    assert_eq!(
        rows[0]["creationIdentity"]["turnId"], "turn:l1-a",
        "the record keeps the identity that started it, not only who retained it"
    );
    // The one field the whole record was once refused for: `actor` is the deciding turn's
    // identity, written as an identity object — not the fork declaration's `user` token and
    // not a one-key tag. A reader that cannot tell "which turn decided" from "somebody" has
    // the wrong record.
    assert_eq!(
        rows[0]["actor"],
        ctx.identity.to_value(),
        "the record names the turn that decided, in full"
    );
    assert_eq!(
        rows[0]["actor"]["sessionId"], "session:l1",
        "the decider's session is part of the attribution"
    );

    // And the record is what a later reader needs: it survives the process handle.
    let again = retention_records(&store);
    assert_eq!(again.len(), 1, "reading does not write");

    let stopped = processes
        .stop_task(&task_id, &ctx.identity, None, "the user stopped it")
        .expect("stop");
    let rows = retention_records(&store);
    assert_eq!(rows.len(), 2, "{rows:?}");
    assert_eq!(rows[1]["action"], "stop");
    assert_eq!(rows[1]["stillRunning"], true);
    assert_eq!(
        rows[1]["actor"],
        ctx.identity.to_value(),
        "the stop names the turn that made it, exactly as the retain did"
    );
    assert_eq!(
        Some(rows[1]["eventId"].as_str().expect("event id")),
        stopped.user_action_event.as_deref()
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_log_past_the_preview_reassembles_through_the_scoped_blob_reader() {
    let root = temp_root("log");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:l1",
        "instance:l1",
        1,
    ))
    .expect("store opens");
    let processes = registry(&store);
    let start = ExecStart::new(Arc::clone(&processes));

    // Past the 1 MiB preview, so the preview cannot be mistaken for the log.
    let total = BACKGROUND_CAPTURE_BYTES + BACKGROUND_LOG_CHUNK_BYTES * 2 + 4096;
    let expected: Vec<u8> = (0..total).map(|index| (index % 251) as u8).collect();
    std::fs::write(root.join("workspace/big.bin"), &expected).expect("fixture file");

    let ctx = ctx(&root, "turn:l1-b");
    let prepared = start
        .prepare(
            &json!({"program": "cmd", "args": ["/c", "type", "big.bin"]}),
            &ctx,
        )
        .expect("prepare");
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .expect("runtime");
    let execution = runtime.block_on(start.execute(&prepared, ctx.clone(), CancelToken::new()));
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "{}",
        execution.summary
    );
    let task_id = execution.details.expect("details")["taskId"]
        .as_str()
        .expect("taskId")
        .to_string();

    let deadline = Instant::now() + Duration::from_secs(60);
    let service = loop {
        let view = processes.service(&task_id, &ctx.identity).expect("read");
        if view["stdout"]["complete"] == json!(true) {
            break view;
        }
        assert!(Instant::now() < deadline, "the log never completed: {view}");
        std::thread::yield_now();
    };

    let mut reassembled = Vec::new();
    let mut offset = 0u64;
    for (index, chunk) in service["stdout"]["chunks"]
        .as_array()
        .expect("chunks")
        .iter()
        .enumerate()
    {
        assert_eq!(chunk["sequence"], json!(index as u64), "{chunk}");
        assert_eq!(chunk["offset"], json!(offset), "{chunk}");
        assert_eq!(chunk["stream"], "stdout", "{chunk}");
        let digest = chunk["blobRef"]["digest"]
            .as_str()
            .unwrap_or_else(|| panic!("every chunk landed: {chunk}"));
        // The same call `blob.read` makes: the digest has to be referenced by a record of this
        // profile, or the answer is a refusal rather than bytes.
        match store
            .read_referenced_blob("profile:l1", digest)
            .expect("the chunk is referenced")
        {
            ReferencedBlob::Bytes(bytes) => {
                assert_eq!(
                    bytes.len() as u64,
                    chunk["length"].as_u64().expect("length")
                );
                offset += bytes.len() as u64;
                reassembled.extend_from_slice(&bytes);
            }
            other => panic!("a chunk reference must be readable bytes: {other:?}"),
        }
    }
    assert_eq!(
        reassembled, expected,
        "the chunk references must reassemble the stream byte for byte"
    );
    assert_eq!(
        service["stdout"]["missingChunks"],
        json!(0),
        "no holes: {service}"
    );
    assert_eq!(
        service["stdout"]["logBytes"].as_u64(),
        Some(expected.len() as u64)
    );
    assert!(
        service["stdout"]["omittedBytes"].as_u64().unwrap_or(0) > 0,
        "the preview must say what it did not keep: {}",
        service["stdout"]["omittedBytes"]
    );

    // The complete-stream reference is still there for a reader that wants one digest.
    let complete = service["stdout"]["blobRef"]["digest"]
        .as_str()
        .expect("the whole stream landed");
    match store
        .read_referenced_blob("profile:l1", complete)
        .expect("the complete stream is referenced")
    {
        ReferencedBlob::Bytes(bytes) => assert_eq!(bytes, expected),
        other => panic!("{other:?}"),
    }

    // Another profile cannot read the same digest: the scope is part of the answer.
    assert!(store
        .read_referenced_blob("profile:other", complete)
        .is_err());

    let _ = processes.stop_task(&task_id, &ctx.identity, None, "test cleanup");
    let _ = std::fs::remove_dir_all(&root);
}

/// The registry's own view of "who owns this" is what the page shows; this pins that the store
/// and the registry agree after a retain, using the same `Map` the answer is built from.
#[test]
fn the_retained_state_a_page_reads_matches_what_was_recorded() {
    let root = temp_root("view");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:l1",
        "instance:l1",
        1,
    ))
    .expect("store opens");
    let processes = registry(&store);
    let ctx = ctx(&root, "turn:l1-c");
    let start = ExecStart::new(Arc::clone(&processes));
    let prepared = start
        .prepare(
            &json!({"program": "ping", "args": ["-n", "60", "127.0.0.1"]}),
            &ctx,
        )
        .expect("prepare");
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .expect("runtime");
    let execution = runtime.block_on(start.execute(&prepared, ctx.clone(), CancelToken::new()));
    let task_id = execution.details.expect("details")["taskId"]
        .as_str()
        .expect("taskId")
        .to_string();
    let retained = processes
        .retain(&task_id, &ctx.identity, Some(1))
        .expect("retain");
    let list = processes.services(&ctx.identity);
    let entry = list["processes"]
        .as_array()
        .expect("processes")
        .iter()
        .find(|entry| entry["taskId"].as_str() == Some(task_id.as_str()))
        .expect("listed")
        .clone();
    let rows = retention_records(&store);
    assert_eq!(
        entry["revision"].as_u64(),
        rows[0]["revision"].as_u64(),
        "the view and the record carry the same revision"
    );
    assert_eq!(
        entry["ownerScope"].as_str(),
        rows[0]["ownerScope"].as_str(),
        "the view and the record carry the same owner"
    );
    assert_eq!(
        entry["userActionEventRef"].as_str(),
        retained.user_action_event.as_deref()
    );
    let _ = processes.stop_task(&task_id, &ctx.identity, None, "test cleanup");
    let _ = std::fs::remove_dir_all(&root);
}
