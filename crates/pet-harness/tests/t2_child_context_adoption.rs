//! §16.3 T2: a finished child's result folded into the parent turn's next request.
//!
//! This file is the machine gate for the data half of the fold. Each test fails when the
//! *rule* is broken, not when a number drifts:
//!
//! * a result the parent model has not been shown is offered, with its summary and a
//!   reference to read the details — and is not offered once it has been read;
//! * acceptance is a **different fact** from `consumed_at`: a result already merged into the
//!   workspace but never shown to the writing model is still offered, because the merge and
//!   the model's knowledge of it are exactly what this batch exists to separate;
//! * an empty scope offers nothing and waits for nothing — a turn that never spawned a child
//!   must not be made to pay the fold;
//! * the closing wait counts only children with no result yet.

use std::path::{Path, PathBuf};

use pet_harness::child_results::StoreChildResults;
use pet_kernel::ports::{ChildResultSource, ChildTurnScope};
use pet_store::{Store, StoreOptions, TaskChildRow, TaskResultRow};

fn scratch(label: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!(
        "pet-t2-child-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_rfc3339_millis().replace(':', "")
    ));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).expect("scratch dir");
    dir
}

fn open_store(root: &Path, label: &str) -> Store {
    let store = Store::open(StoreOptions::new(
        root.join(format!("store-{label}")),
        "profile:test",
        "instance:t2",
        1,
    ))
    .expect("store opens");
    // F3B C2: results are collected per **session/branch**, and the branch is only knowable
    // through the parent turn's row. A real spawn always happens inside a recorded turn
    // (`record_turn_start` precedes it), so the fixture records one too — without it this file
    // would be describing a store the product cannot produce.
    let identity = pet_kernel::Identity::new(
        "profile:test",
        "instance:t2",
        1,
        "backend:local-harness",
        "session-1",
        "main",
    )
    .with_turn(PARENT_TURN);
    store
        .record_turn_start(&identity, PARENT_TURN, None)
        .expect("the parent turn is recorded");
    store
}

const PARENT_TURN: &str = "turn-parent-1";

fn scope(turn_id: &str) -> ChildTurnScope {
    ChildTurnScope {
        session_id: "session-1".to_string(),
        branch_id: "main".to_string(),
        turn_id: turn_id.to_string(),
    }
}

fn child(task_id: &str, state: &str) -> TaskChildRow {
    TaskChildRow {
        task_id: task_id.to_string(),
        parent_turn_id: PARENT_TURN.to_string(),
        parent_session_id: "session-1".to_string(),
        child_session_id: format!("child-of-{task_id}"),
        workspace_mode: "read_only".to_string(),
        allowed_paths: vec!["workspace".to_string()],
        reserved_requests: 3,
        state: state.to_string(),
        created_at: "2026-11-18T00:00:00.000Z".to_string(),
        updated_at: "2026-11-18T00:00:00.000Z".to_string(),
        // An old row: nobody recorded a role or an execution identity (F2 §13.1).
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
    }
}

fn result(task_id: &str, revision: u64, summary: &str) -> TaskResultRow {
    TaskResultRow {
        task_id: task_id.to_string(),
        parent_turn_id: PARENT_TURN.to_string(),
        result_revision: revision,
        kind: "committed".to_string(),
        summary: summary.to_string(),
        result_ref: format!("task-result://{task_id}/{revision}"),
        artifact_refs: "[]".to_string(),
        verification_state: "verified".to_string(),
        base_digest: "blake3:base".to_string(),
        changed_paths: "[]".to_string(),
        requests_used: 2,
        recorded_at: "2026-11-18T00:01:00.000Z".to_string(),
        consumed_at: None,
        merge_committed_at: None,
        merge_claim_at: None,
    }
}

/// A result the model has not read is offered, with a summary and a way to read the rest.
#[test]
fn unread_result_is_offered_with_a_reference() {
    let root = scratch("offered");
    let store = open_store(&root, "offered");
    store
        .task_record_result(result("tk-1", 1, "the parser was split into two modules"))
        .expect("record");
    let source = StoreChildResults::new(store.clone());

    let adoption = source
        .adopted_for_turn(&scope(PARENT_TURN))
        .expect("a read result is offered");

    assert!(
        adoption.text.contains("tk-1"),
        "the block must name which child it is about: {}",
        adoption.text
    );
    assert!(
        adoption
            .text
            .contains("the parser was split into two modules"),
        "the block must carry the child's own summary: {}",
        adoption.text
    );
    assert!(
        adoption.text.contains("task-result://tk-1/1"),
        "the block must say where the details are: {}",
        adoption.text
    );
    assert_eq!(adoption.refs, vec!["tk-1@1".to_string()]);
}

/// Once the request that carried it was answered, the same block is not offered again.
#[test]
fn read_result_is_not_offered_again() {
    let root = scratch("accepted");
    let store = open_store(&root, "accepted");
    store
        .task_record_result(result("tk-1", 1, "done"))
        .expect("record");
    let source = StoreChildResults::new(store.clone());
    let adoption = source
        .adopted_for_turn(&scope(PARENT_TURN))
        .expect("offered");

    source.accepted(&scope(PARENT_TURN), &adoption.refs);

    assert!(
        source.adopted_for_turn(&scope(PARENT_TURN)).is_none(),
        "an accepted result must not be folded twice"
    );
    assert!(
        store
            .task_results_unaccepted(PARENT_TURN)
            .expect("read")
            .is_empty(),
        "the receipt has to live in the store, not in the process"
    );
}

/// Acceptance is not the same fact as the workspace merge.
///
/// This is the defect the batch exists to remove: `consumed_at` can be written while the
/// model that writes the answer never saw the summary. A test that accepted one for the
/// other would pass while the user reads an answer that contradicts the files on disk.
#[test]
fn merged_but_unread_result_is_still_offered() {
    let root = scratch("merged-unread");
    let store = open_store(&root, "merged-unread");
    store
        .task_record_result(result("tk-1", 1, "renamed the helper"))
        .expect("record");
    store
        .task_mark_consumed("tk-1", 1, "2026-11-18T00:02:00.000Z")
        .expect("mark consumed");
    let source = StoreChildResults::new(store.clone());

    let adoption = source
        .adopted_for_turn(&scope(PARENT_TURN))
        .expect("a merged result the model never read is still offered");

    assert!(
        adoption.text.contains("merged into the workspace: yes"),
        "the model has to be able to tell the merge already happened: {}",
        adoption.text
    );
}

/// A second acceptance does not move the first timestamp.
#[test]
fn acceptance_is_idempotent() {
    let root = scratch("idempotent");
    let store = open_store(&root, "idempotent");
    store
        .task_record_result(result("tk-1", 1, "done"))
        .expect("record");
    let source = StoreChildResults::new(store.clone());

    source.accepted(&scope(PARENT_TURN), &["tk-1@1".to_string()]);
    source.accepted(&scope(PARENT_TURN), &["tk-1@1".to_string()]);

    assert!(source.adopted_for_turn(&scope(PARENT_TURN)).is_none());
}

/// A scope with no turn offers nothing and waits for nothing.
#[test]
fn empty_scope_offers_nothing() {
    let root = scratch("empty-scope");
    let store = open_store(&root, "empty-scope");
    store
        .task_record_result(result("tk-1", 1, "done"))
        .expect("record");
    store
        .task_record_spawn(child("tk-1", "running"))
        .expect("child");
    let source = StoreChildResults::new(store);

    assert!(
        source.adopted_for_turn(&scope("")).is_none(),
        "a scope with no turn is a caller that started no turn"
    );
    assert_eq!(
        source.still_running(&scope("")),
        0,
        "and it must not make anybody wait"
    );
}

/// The closing wait counts only children that produced no result yet.
#[test]
fn closing_wait_counts_only_unsettled_children() {
    let root = scratch("still-running");
    let store = open_store(&root, "still-running");
    for (id, state) in [
        ("tk-running", "running"),
        ("tk-spawned", "spawned"),
        ("tk-done", "committed"),
        ("tk-failed", "failed"),
    ] {
        store
            .task_record_spawn(child(id, state))
            .expect("record child");
    }
    let source = StoreChildResults::new(store);

    assert_eq!(
        source.still_running(&scope(PARENT_TURN)),
        2,
        "a child that already has a verdict is not something to wait for"
    );
}

/// A long summary is elided on a character boundary, not a byte boundary.
///
/// The real summaries in this project are Chinese, so a byte slice would panic — and a
/// panic inside context assembly is a turn that delivers nothing.
#[test]
fn long_summary_is_elided_without_splitting_a_character() {
    let root = scratch("elide");
    let store = open_store(&root, "elide");
    let long = "重构了解析器并把结果缓存起来。".repeat(200);
    store
        .task_record_result(result("tk-long", 1, &long))
        .expect("record");
    let source = StoreChildResults::new(store);

    let adoption = source
        .adopted_for_turn(&scope(PARENT_TURN))
        .expect("offered");

    assert!(
        adoption.text.contains('…'),
        "an elided summary says so instead of ending mid-sentence"
    );
    assert!(
        adoption.text.chars().count() < long.chars().count(),
        "the block must be smaller than the summary it elides"
    );
}
