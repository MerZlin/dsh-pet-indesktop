//! Retention pairing for task results, exec terminals, messages and late log references.
//!
//! One rule pairs every lane fact with its receipt identities across the session lineage:
//! a consumption record (`async_consumed`, or a legacy `*_accepted` marker) survives while the
//! fact it consumes is still present anywhere in the session, and a fact that is unconsumed on
//! its own branch survives no matter how old it is. A result index row (`task_results`) that is
//! already eventized never resurrects through the legacy fallback once its event is pruned or
//! hidden; only a genuinely un-eventized legacy row keeps the compatibility fallback.

use std::path::{Path, PathBuf};

use pet_kernel::event::Category;
use pet_kernel::ids::Identity;
use pet_kernel::time::{format_rfc3339_millis, now_epoch_millis};
use pet_store::branch::BranchForkRequest;
use pet_store::{NewEvent, RetentionPolicy, Store, StoreOptions, TaskResultRow};
use serde_json::{json, Value};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-retention-task-lane-{label}-{}-{}",
        std::process::id(),
        now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("temp root");
    root
}

fn open_with(root: &Path, policy: Option<RetentionPolicy>) -> Store {
    let mut options = StoreOptions::new(root.join("store"), "profile:test", "instance:writer", 1);
    options.retention = policy;
    Store::open(options).expect("store opens")
}

fn identity(session: &str, branch: &str, turn: &str) -> Identity {
    Identity::new(
        "profile:test",
        "instance:writer",
        1,
        "backend:local-harness",
        session,
        branch,
    )
    .with_turn(turn)
}

fn aged(identity: &Identity, event_id: &str, payload: Value) -> NewEvent {
    let mut event = NewEvent::new(event_id, Category::Branch, identity, payload);
    event.recorded_at =
        format_rfc3339_millis(now_epoch_millis().saturating_sub(30 * 86_400 * 1000));
    event
}

fn fresh_intent(identity: &Identity, event_id: &str) -> NewEvent {
    NewEvent::new(
        event_id,
        Category::UserIntent,
        identity,
        json!({
            "submissionId": "submission:noise",
            "acceptanceReceiptRef": "receipt:noise",
            "intentKind": "user_message",
            "sourceKind": "cli",
            "payloadDigest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
            "canonicalizationVersion": "g1-cjson-v1",
        }),
    )
}

fn started(identity: &Identity, task: &str, revision: u64) -> NewEvent {
    aged(
        identity,
        &format!("event:started-{task}-{revision}"),
        json!({
            "kind": "background_started",
            "taskId": task,
            "revision": revision,
            "program": "worker",
        }),
    )
}

fn ended(identity: &Identity, task: &str, revision: u64) -> NewEvent {
    aged(
        identity,
        &format!("event:ended-{task}-{revision}"),
        json!({
            "kind": "background_ended",
            "taskId": task,
            "revision": revision,
            "program": "worker",
            "status": "completed",
            "exitCode": 0,
            "stopReason": null,
            "stdoutRef": null,
            "stderrRef": null,
        }),
    )
}

fn exec_accepted(identity: &Identity, task: &str, revision: u64) -> NewEvent {
    aged(
        identity,
        &format!("event:accepted-{task}-{revision}"),
        json!({
            "kind": "background_accepted",
            "taskId": task,
            "revision": revision,
        }),
    )
}

fn task_result_accepted(identity: &Identity, task: &str, revision: u64) -> NewEvent {
    aged(
        identity,
        &format!(
            "event:task-result-accepted-{}-{revision}",
            task.replace(':', "-")
        ),
        json!({
            "kind": "task_result_accepted",
            "taskId": task,
            "resultRevision": revision,
        }),
    )
}

fn response_accepted(identity: &Identity, task: &str, response_id: &str) -> NewEvent {
    aged(
        identity,
        &format!("event:response-accepted-{}", response_id.replace(':', "-")),
        json!({
            "kind": "task_response_accepted",
            "taskId": task,
            "runGeneration": 1,
            "responseId": response_id,
        }),
    )
}

fn guidance(identity: &Identity, task: &str, message_id: &str) -> NewEvent {
    aged(
        identity,
        &format!("event:guidance-{}", message_id.replace(':', "-")),
        json!({
            "kind": "task_guidance",
            "taskId": task,
            "runGeneration": 1,
            "messageId": message_id,
            "message": "guidance body",
            "parentTurnId": "turn:t",
            "sourceKind": "integration",
            "source": "coordinator",
        }),
    )
}

fn guidance_accepted(identity: &Identity, task: &str, message_id: &str) -> NewEvent {
    aged(
        identity,
        &format!("event:guidance-acc-{}", message_id.replace(':', "-")),
        json!({
            "kind": "task_guidance_accepted",
            "taskId": task,
            "runGeneration": 1,
            "messageId": message_id,
        }),
    )
}

fn response(identity: &Identity, task: &str, response_id: &str) -> NewEvent {
    aged(
        identity,
        &format!("event:response-{}", response_id.replace(':', "-")),
        json!({
            "kind": "task_response",
            "taskId": task,
            "runGeneration": 1,
            "responseId": response_id,
            "responseKind": "finding",
            "summary": "found it",
            "message": "response body",
            "parentTurnId": "turn:t",
            "sourceKind": "integration",
            "source": "subagent",
        }),
    )
}

fn consumed(identity: &Identity, label: &str, receipt: &str) -> NewEvent {
    aged(
        identity,
        &format!("event:consumed-{}", label.replace([':', '@'], "-")),
        json!({
            "kind": "async_consumed",
            "requestId": format!("request:{label}"),
            "receipt": receipt,
        }),
    )
}

fn task_result_row(task_id: &str, turn: &str, revision: u64, summary: &str) -> TaskResultRow {
    TaskResultRow {
        task_id: task_id.to_string(),
        parent_turn_id: turn.to_string(),
        result_revision: revision,
        kind: "committed".to_string(),
        summary: summary.to_string(),
        result_ref: format!("task-result://{task_id}/{revision}"),
        artifact_refs: "[]".to_string(),
        verification_state: "unverified".to_string(),
        base_digest: String::new(),
        changed_paths: "[]".to_string(),
        requests_used: 1,
        recorded_at: format_rfc3339_millis(now_epoch_millis().saturating_sub(30 * 86_400 * 1000)),
        consumed_at: None,
        merge_committed_at: None,
        merge_claim_at: None,
    }
}

fn publish_all(store: &Store, session: &str, branch: &str) {
    let high = store
        .durable_high_watermark(session, branch)
        .expect("watermark");
    if high > 0 {
        store
            .publish_through(session, branch, high)
            .expect("publish");
    }
}

fn drain_until_quiet(store: &Store) {
    for _ in 0..20 {
        let outcome = store.prune().expect("prune");
        if outcome.pruned_rows == 0 {
            return;
        }
    }
    panic!("retention did not settle in 20 passes");
}

fn tiny_policy() -> RetentionPolicy {
    RetentionPolicy::from_limits(1, 60).with_rows_per_pass(100)
}

fn lane_kinds(store: &Store, session: &str, branch: &str) -> Vec<String> {
    store
        .read_all_events(session, branch)
        .expect("events")
        .into_iter()
        .filter(|event| event.category == Category::Branch)
        .filter_map(|event| {
            event
                .payload
                .get("kind")
                .and_then(Value::as_str)
                .map(str::to_string)
        })
        .collect()
}

#[test]
fn partial_ack_four_classes_do_not_resurrect_after_retention_reopen_and_fork() {
    let root = temp_root("partial-ack");
    let policy = tiny_policy();
    let session = "session:partial";
    let branch = "branch:main";
    let turn = "turn:t";
    {
        let store = open_with(&root, Some(policy));
        let id = identity(session, branch, turn);
        store
            .record_turn_start(&id, turn, None)
            .expect("turn start");
        store
            .task_record_result(task_result_row(
                "task:partial",
                turn,
                1,
                "task result consumed by reply",
            ))
            .expect("task result");
        let written = store
            .append_events(vec![
                started(&id, "bg-p1", 1),
                ended(&id, "bg-p1", 1),
                guidance(&id, "task:partial", "message:g1"),
                response(&id, "task:partial", "response:r1"),
                // Partial ACK: the legacy acceptance succeeded for exec and guidance while the
                // replayable consumption fact is the only marker for the other two classes.
                exec_accepted(&id, "bg-p1", 1),
                guidance_accepted(&id, "task:partial", "message:g1"),
                consumed(&id, "task", "task:partial@1"),
                consumed(&id, "exec", "exec:bg-p1@1"),
                consumed(&id, "guidance", "guidance:message:g1@1"),
                consumed(&id, "response", "reply:response:r1@1"),
            ])
            .expect("lane facts");
        let high = written
            .iter()
            .map(|event| event.sequence)
            .max()
            .unwrap_or(0);
        store
            .publish_through(session, branch, high)
            .expect("publish lane facts");
        store
            .record_turn_terminal(turn, "completed", "event:turn-terminal")
            .expect("terminal");
        assert!(
            store
                .task_results_unaccepted_in_scope(session, branch)
                .expect("unaccepted")
                .is_empty(),
            "all four classes are consumed before retention"
        );
    }

    {
        let store = open_with(&root, Some(policy));
        drain_until_quiet(&store);
    }

    let store = open_with(&root, Some(policy));
    let id = identity(session, branch, turn);
    assert!(
        store
            .task_results_unaccepted_in_scope(session, branch)
            .expect("unaccepted")
            .is_empty(),
        "a consumed task result must not resurrect from the legacy index after its event is pruned"
    );
    assert_eq!(
        store
            .task_results_in_scope(session, branch)
            .expect("results")
            .len(),
        0,
        "no eventized result row reappears through the legacy fallback"
    );
    assert!(
        store
            .task_result_in_scope(session, branch, "task:partial", 1)
            .expect("exact")
            .is_none(),
        "exact legacy SQL must not resurrect a pruned eventized result"
    );
    let lane_exec = store
        .branch_lane_events_in_lineage(
            session,
            branch,
            &[
                "background_started",
                "background_ended",
                "background_accepted",
            ],
        )
        .expect("exec lane");
    assert!(
        lane_exec.iter().all(|event| {
            !(event.payload["kind"] == json!("background_ended")
                && event.payload["taskId"] == json!("bg-p1"))
        }),
        "the consumed exec terminal is reclaimed instead of resurrecting: {lane_exec:?}"
    );
    let kinds = lane_kinds(&store, session, branch);
    assert!(
        !kinds.iter().any(|kind| kind == "task_response"),
        "a response consumed only by async_consumed is reclaimed: {kinds:?}"
    );
    assert!(
        !kinds.iter().any(|kind| kind == "task_result"),
        "a task result consumed only by async_consumed is reclaimed: {kinds:?}"
    );

    // Fork after reopen: a cut after a fresh anchor inherits nothing that was reclaimed.
    // Two fresh records are written because the pruned branch has no retained record before
    // the cut; the fork itself needs a non-empty prefix to cut in front of.
    let pre_anchor = fresh_intent(&id, "event:partial-pre-anchor");
    let anchor = fresh_intent(&id, "event:partial-anchor");
    store
        .append_events(vec![pre_anchor, anchor.clone()])
        .expect("anchor appended");
    publish_all(&store, session, branch);
    store
        .record_branch_fork(BranchForkRequest::recall(
            &id,
            "event:partial-fork",
            "branch:fork",
            turn,
            &anchor.event_id,
        ))
        .expect("fork");
    assert!(store
        .task_results_unaccepted_in_scope(session, "branch:fork")
        .expect("unaccepted fork")
        .is_empty());
    assert!(store
        .task_results_in_scope(session, "branch:fork")
        .expect("results fork")
        .is_empty());
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn consumption_survives_while_the_fact_is_visible_and_replays_through_a_fork() {
    let root = temp_root("keep-lineage");
    let policy = tiny_policy();
    let session = "session:keep";
    let parent_branch = "branch:parent";
    let child_branch = "branch:child";
    let parent_turn = "turn:p";
    let child_turn = "turn:c";
    let parent = identity(session, parent_branch, parent_turn);
    let child = identity(session, child_branch, child_turn);

    let store = open_with(&root, Some(policy));
    store
        .record_turn_start(&parent, parent_turn, None)
        .expect("parent turn");
    store
        .task_record_result(task_result_row(
            "task:keep",
            parent_turn,
            1,
            "kept task result",
        ))
        .expect("task result");
    let facts = store
        .append_events(vec![
            started(&parent, "bg-keep", 1),
            ended(&parent, "bg-keep", 1),
            guidance(&parent, "task:keep", "message:keep"),
            response(&parent, "task:keep", "response:keep"),
        ])
        .expect("facts");
    let high = facts.iter().map(|event| event.sequence).max().unwrap_or(0);
    store
        .publish_through(session, parent_branch, high)
        .expect("publish facts");
    let anchor = fresh_intent(&parent, "event:keep-anchor");
    store.append_events(vec![anchor.clone()]).expect("anchor");
    publish_all(&store, session, parent_branch);
    store
        .record_turn_terminal(parent_turn, "completed", "event:parent-terminal")
        .expect("parent terminal");

    store
        .record_branch_fork(BranchForkRequest::recall(
            &parent,
            "event:keep-fork",
            child_branch,
            parent_turn,
            &anchor.event_id,
        ))
        .expect("fork child");
    store
        .record_turn_start(&child, child_turn, None)
        .expect("child turn");
    let child_consume = store
        .append_events(vec![
            consumed(&child, "task", "task:keep@1"),
            consumed(&child, "exec", "exec:bg-keep@1"),
            consumed(&child, "guidance", "guidance:message:keep@1"),
            consumed(&child, "response", "reply:response:keep@1"),
            task_result_accepted(&child, "task:keep", 1),
            exec_accepted(&child, "bg-keep", 1),
            guidance_accepted(&child, "task:keep", "message:keep"),
            response_accepted(&child, "task:keep", "response:keep"),
        ])
        .expect("child consumption");
    let child_high = child_consume
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    store
        .publish_through(session, child_branch, child_high)
        .expect("publish child consumption");
    store
        .record_turn_terminal(child_turn, "completed", "event:child-terminal")
        .expect("child terminal");

    drain_until_quiet(&store);
    drop(store);

    let store = open_with(&root, Some(policy));
    // The parent still owes every fact to its own reader, so facts stay visible.
    let parent_state = pet_harness_free_exec(&store, session, parent_branch);
    assert!(
        parent_state.iter().any(|payload| {
            payload["kind"] == json!("background_ended") && payload["taskId"] == json!("bg-keep")
        }),
        "the parent fact remains visible: {parent_state:?}"
    );
    assert!(
        store
            .task_results_in_scope(session, parent_branch)
            .expect("parent results")
            .iter()
            .any(|row| row.task_id == "task:keep" && row.result_revision == 1),
        "the parent's task result remains visible"
    );
    // The child's consumption records are retained while those facts are visible anywhere in
    // the session.
    let child_facts = store
        .branch_lane_events_in_lineage(
            session,
            child_branch,
            &["async_consumed", "task_result", "background_ended"],
        )
        .expect("child lineage");
    let consumed_receipts: Vec<&str> = child_facts
        .iter()
        .filter(|event| event.payload["kind"] == json!("async_consumed"))
        .filter_map(|event| event.payload["receipt"].as_str())
        .collect();
    for receipt in [
        "task:keep@1",
        "exec:bg-keep@1",
        "guidance:message:keep@1",
        "reply:response:keep@1",
    ] {
        assert!(
            consumed_receipts.contains(&receipt),
            "consumption {receipt} must stay while its fact is visible: {consumed_receipts:?}"
        );
    }
    let legacy_markers = store
        .branch_lane_events_in_lineage(
            session,
            child_branch,
            &[
                "task_result_accepted",
                "background_accepted",
                "task_guidance_accepted",
                "task_response_accepted",
            ],
        )
        .expect("child markers");
    assert_eq!(
        legacy_markers
            .iter()
            .filter(|event| {
                matches!(
                    event.payload["kind"].as_str(),
                    Some(
                        "task_result_accepted"
                            | "background_accepted"
                            | "task_guidance_accepted"
                            | "task_response_accepted"
                    )
                )
            })
            .count(),
        4,
        "legacy acceptance markers stay while the parent facts remain visible"
    );
    assert!(
        store
            .task_results_unaccepted_in_scope(session, child_branch)
            .expect("child unaccepted")
            .is_empty(),
        "the inherited task result is still consumed on the child"
    );

    // Fork from the child after reopen: the grandchild inherits both the facts and the
    // consumption facts through the lineage cut.
    let grand_anchor = fresh_intent(&child, "event:grand-anchor");
    store
        .append_events(vec![grand_anchor.clone()])
        .expect("grand anchor");
    publish_all(&store, session, child_branch);
    store
        .record_branch_fork(BranchForkRequest::recall(
            &child,
            "event:grand-fork",
            "branch:grand",
            child_turn,
            &grand_anchor.event_id,
        ))
        .expect("fork grandchild");
    assert!(
        store
            .task_results_unaccepted_in_scope(session, "branch:grand")
            .expect("grand unaccepted")
            .is_empty(),
        "the grandchild inherits consumption for the task result"
    );
    let grand_events = store
        .branch_lane_events_in_lineage(session, "branch:grand", &["async_consumed"])
        .expect("grand lineage");
    assert_eq!(
        grand_events
            .iter()
            .filter(|event| event.payload["kind"] == json!("async_consumed"))
            .count(),
        4,
        "all four consumption records travel through the grandchild cut"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// Reads branch lane payloads without needing pet-harness from the store test crate.
fn pet_harness_free_exec(store: &Store, session: &str, branch: &str) -> Vec<Value> {
    store
        .branch_lane_events_in_lineage(
            session,
            branch,
            &[
                "background_started",
                "background_ended",
                "background_output_finalized",
            ],
        )
        .expect("lane lineage")
        .into_iter()
        .map(|event| event.payload)
        .collect()
}

#[test]
fn late_output_finalized_is_retained_with_its_run_until_recoverable() {
    let root = temp_root("output");
    let policy = tiny_policy();
    let session = "session:out";
    let branch = "branch:main";
    let turn = "turn:t";
    let id = identity(session, branch, turn);
    let blob = {
        let store = open_with(&root, Some(policy));
        store
            .record_turn_start(&id, turn, None)
            .expect("turn start");
        let output = store.put_blob(b"late stdout bytes").expect("put blob");
        let blob_json = serde_json::to_value(&output).expect("blob json");
        let started_event = started(&id, "bg-out", 1);
        let ended_event = ended(&id, "bg-out", 1);
        let mut finalized = aged(
            &id,
            "event:output-finalized",
            json!({
                "kind": "background_output_finalized",
                "taskId": "bg-out",
                "revision": 1,
                "stream": "stdout",
                "blobRef": blob_json,
                "complete": true,
                "error": null,
            }),
        );
        // Durable but not published: retention must not touch it and a reopen must keep it.
        let unpublished = store
            .append_events(vec![
                started_event.clone(),
                ended_event.clone(),
                finalized.clone(),
            ])
            .expect("durable events");
        assert!(
            unpublished
                .iter()
                .all(|event| event.watermark.published_at.is_none()),
            "fixture needs an unpublished finalized row"
        );
        store
            .publish_through(session, branch, unpublished[1].sequence)
            .expect("publish started and ended only");
        let _ = &mut finalized;
        store
            .record_turn_terminal(turn, "completed", "event:turn-terminal")
            .expect("terminal");
        drain_until_quiet(&store);
        drop(store);

        let store = open_with(&root, Some(policy));
        let rows = store.read_all_events(session, branch).expect("events");
        let kept = rows
            .iter()
            .find(|event| event.event_id == "event:output-finalized")
            .expect("unpublished output_finalized survives prune and reopen");
        assert!(
            kept.watermark.published_at.is_none(),
            "the row is still unpublished after reopen"
        );
        PublishOutput {
            store,
            output,
            blob_json,
        }
    };
    let PublishOutput {
        store,
        output,
        blob_json,
    } = blob;
    let high = store
        .durable_high_watermark(session, branch)
        .expect("watermark");
    store
        .publish_through(session, branch, high)
        .expect("publish finalized");

    // The terminal is still unconsumed, so its late log reference and bytes stay.
    drain_until_quiet(&store);
    drop(store);
    let store = open_with(&root, Some(policy));
    let facts = pet_harness_free_exec(&store, session, branch);
    let terminal = facts
        .iter()
        .find(|payload| payload["kind"] == json!("background_ended"))
        .expect("terminal survives");
    assert_eq!(terminal["taskId"], json!("bg-out"));
    let finalized = facts
        .iter()
        .find(|payload| payload["kind"] == json!("background_output_finalized"))
        .expect("late output reference survives while the run is unconsumed");
    assert_eq!(finalized["blobRef"], blob_json);
    assert!(
        store.blobs().exists(&output.digest),
        "the referenced late log bytes are retained with the run"
    );

    // Consume the terminal: only now may the run, its late reference and the bytes go.
    let accepted = exec_accepted(&id, "bg-out", 1);
    store
        .append_events(vec![accepted])
        .expect("accept terminal");
    publish_all(&store, session, branch);
    drain_until_quiet(&store);
    let rows = store
        .read_all_events(session, branch)
        .expect("events after drain");
    assert!(
        !rows
            .iter()
            .any(|event| event.payload["kind"] == json!("background_output_finalized")),
        "once the run is gone, its late reference is collectable"
    );
    assert!(
        !store.blobs().exists(&output.digest),
        "the late blob is collected with the run"
    );
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}

struct PublishOutput {
    store: Store,
    output: pet_kernel::BlobRef,
    blob_json: Value,
}

#[test]
fn pruned_eventized_results_do_not_resurrect_through_the_legacy_index() {
    let root = temp_root("legacy-index");
    let policy = tiny_policy();
    let session = "session:legacy-index";
    let branch = "branch:main";
    let turn = "turn:t";
    let id = identity(session, branch, turn);
    {
        let store = open_with(&root, Some(policy));
        store
            .record_turn_start(&id, turn, None)
            .expect("turn start");
        store
            .task_record_result(task_result_row("task:evt", turn, 1, "eventized result"))
            .expect("eventized result");
        let consume = consumed(&id, "evt", "task:evt@1");
        store.append_events(vec![consume]).expect("consumption");
        publish_all(&store, session, branch);
        store
            .record_turn_terminal(turn, "completed", "event:turn-terminal")
            .expect("terminal");
        drop(store);
    }
    // A genuinely un-eventized legacy row: no lane event was ever written for it.
    {
        let raw = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
            .expect("raw open");
        raw.execute(
            "INSERT INTO task_results \
             (task_id, parent_turn_id, result_revision, kind, summary, result_ref, \
              artifact_refs, verification_state, base_digest, changed_paths, requests_used, \
              recorded_at, consumed_at) \
             VALUES ('task:legacy', ?1, 1, 'committed', 'legacy result', \
              'task-result://task:legacy/1', '[]', 'unverified', '', '[]', 1, \
              '2026-11-18T00:00:00.000Z', NULL)",
            rusqlite::params![turn],
        )
        .expect("legacy row inserted");
    }

    let store = open_with(&root, Some(policy));
    drain_until_quiet(&store);
    drop(store);
    let store = open_with(&root, Some(policy));

    let results: Vec<String> = store
        .task_results_in_scope(session, branch)
        .expect("results in scope")
        .into_iter()
        .map(|row| row.task_id)
        .collect();
    assert_eq!(
        results,
        vec!["task:legacy".to_string()],
        "only the genuinely un-eventized legacy row uses the fallback"
    );
    let unaccepted: Vec<String> = store
        .task_results_unaccepted_in_scope(session, branch)
        .expect("unaccepted in scope")
        .into_iter()
        .map(|row| row.task_id)
        .collect();
    assert_eq!(
        unaccepted,
        vec!["task:legacy".to_string()],
        "the pruned eventized result is not offered again as unaccepted"
    );
    assert!(
        store
            .task_result_in_scope(session, branch, "task:evt", 1)
            .expect("exact eventized")
            .is_none(),
        "exact legacy SQL does not resurrect the eventized row"
    );
    assert!(store
        .task_result_in_scope(session, branch, "task:legacy", 1)
        .expect("exact legacy")
        .is_some());
    assert!(
        store
            .task_latest_result_in_scope(session, branch, "task:evt")
            .expect("latest eventized")
            .is_none(),
        "latest legacy SQL does not resurrect the eventized row"
    );
    assert!(store
        .task_latest_result_in_scope(session, branch, "task:legacy")
        .expect("latest legacy")
        .is_some());
    let _ = std::fs::remove_dir_all(&root);
}
