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
        origin: None,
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
    let entry = pet_store::tasks::MergeEntry::new("tk-1".to_string(), 1);
    store
        .claim_merge_results(std::slice::from_ref(&entry), "2026-11-18T00:02:00.000Z")
        .expect("merge claim");
    store
        .commit_merge_results(&[entry], "2026-11-18T00:03:00.000Z")
        .expect("merge committed");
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

#[test]
fn a_failed_result_read_is_unavailable_and_recovers_without_a_new_event() {
    let root = scratch("read-failure-recovery");
    let store = Store::open(StoreOptions::new(
        root.join("store-read-failure-recovery"),
        "profile:test",
        "instance:t2",
        1,
    ))
    .expect("store opens");
    let turn_id = "turn:parent-1";
    let identity = pet_kernel::Identity::new(
        "profile:test",
        "instance:t2",
        1,
        "backend:local-harness",
        "session:read-failure",
        "branch:main",
    )
    .with_turn(turn_id);
    store
        .record_turn_start(&identity, turn_id, None)
        .expect("record the parent turn");
    let appended = store
        .append_events(vec![pet_store::NewEvent::new(
            "event:task-result-read-failure",
            pet_kernel::event::Category::Branch,
            &identity,
            serde_json::json!({
                "kind": "task_result",
                "taskId": "tk-1",
                "resultRevision": 1,
                "parentTurnId": turn_id,
                "resultKind": "committed",
                "summary": "durable child output",
                "resultRef": "task-result://tk-1/1",
                "artifactRefs": "[]",
                "verificationState": "verified",
                "baseDigest": "blake3:base",
                "changedPaths": "[]",
                "requestsUsed": 2,
                "recordedAt": "2026-11-18T00:01:00.000Z",
                "origin": "model_task_spawn"
            }),
        )])
        .expect("write the result lane");
    store
        .publish_through(
            &identity.session_id,
            &identity.branch_id,
            appended[0].sequence,
        )
        .expect("publish the result lane");
    let scope = ChildTurnScope {
        session_id: identity.session_id.clone(),
        branch_id: identity.branch_id.clone(),
        turn_id: turn_id.to_string(),
    };
    let source = StoreChildResults::new(store.clone());
    let connection = rusqlite::Connection::open(pet_store::schema::db_path(
        &root.join("store-read-failure-recovery"),
    ))
    .expect("open raw store");
    let (row_id, digest): (i64, String) = connection
        .query_row(
            "SELECT row_id, row_digest FROM events \
             WHERE json_extract(envelope, '$.payload.kind') = 'task_result'",
            [],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .expect("the result has a durable lane row");
    connection
        .execute(
            "UPDATE events SET row_digest = 'sha256:corrupt' WHERE row_id = ?1",
            [row_id],
        )
        .expect("inject a read failure");

    let unavailable = source
        .adopted_for_turn(&scope)
        .expect("a failed read is explicit, not an empty result");
    assert!(unavailable.text.contains("temporarily unavailable"));
    assert!(unavailable.refs.is_empty());

    connection
        .execute(
            "UPDATE events SET row_digest = ?2 WHERE row_id = ?1",
            rusqlite::params![row_id, digest],
        )
        .expect("restore the durable row");
    let recovered = source
        .adopted_for_turn(&scope)
        .expect("the same visible result is readable after recovery");
    assert!(recovered.text.contains("durable child output"));
    assert_eq!(recovered.refs, vec!["tk-1@1".to_string()]);
}

/// The fixed part of a result line (long id, its source, and the `task.read` handle) is what
/// makes it readable and recallable. When even that does not fit the page budget, the fact is
/// deferred whole instead of being confirmed with a receipt for a line the page could not hold.
#[test]
fn a_fixed_part_larger_than_the_budget_defers_the_result_without_a_receipt() {
    let root = scratch("fixed-over-budget");
    let store = open_store(&root, "fixed-over-budget");
    let task_id = format!("tk-{}", "i".repeat(1_200));
    store
        .task_record_result(result(&task_id, 1, "body"))
        .expect("record");
    let source = StoreChildResults::new(store).with_token_budget(200);

    let adoption = source.adopted_for_turn(&scope(PARENT_TURN));

    assert!(
        adoption.is_none(),
        "the fixed line alone exceeds the page budget; it must not carry a receipt: {:?}",
        adoption.map(|adoption| (adoption.text, adoption.refs))
    );
}

/// A budget that only fits the fixed line still shows a recallable fact: the line names the
/// task, its `task.read` arguments and its result reference, and fits the budget.
#[test]
fn a_budget_that_allows_only_the_fixed_line_keeps_the_recall_handle() {
    let root = scratch("compact-recall");
    let store = open_store(&root, "compact-recall");
    let summary = "the full body ".repeat(200);
    store
        .task_record_result(result("tk-1", 1, &summary))
        .expect("record");
    let budget = 215;
    let source = StoreChildResults::new(store).with_token_budget(budget);

    let adoption = source
        .adopted_for_turn(&scope(PARENT_TURN))
        .expect("a compact result still travels");

    assert_eq!(adoption.refs, vec!["tk-1@1".to_string()]);
    assert!(
        pet_context::estimate_tokens(&adoption.text) <= budget,
        "the page fits its budget: {} against {budget}",
        pet_context::estimate_tokens(&adoption.text)
    );
    assert!(adoption.text.contains("tk-1"), "the fact is named");
    assert!(
        adoption.text.contains("task.read") && adoption.text.contains("task-result://tk-1/1"),
        "the compact form keeps the recall handle: {}",
        adoption.text
    );
}
