//! Child results and context acceptance are parent-branch facts replayed through lineage cuts.

use std::path::{Path, PathBuf};

use serde_json::json;

use pet_harness::child_results::StoreChildResults;
use pet_harness::task_messages::{
    accept_scope_receipt, read_task_branch, GuidanceRecord, ResponseRecord, TaskMessages,
};
use pet_kernel::event::Category;
use pet_kernel::ports::{ChildResultSource, ChildTurnScope};
use pet_kernel::Identity;
use pet_store::branch::BranchForkRequest;
use pet_store::{NewEvent, Store, StoreOptions, TaskChildRow, TaskResultRow};

const SESSION: &str = "session:branch-result";
const MAIN: &str = "branch:main";
const PROFILE: &str = "profile:branch-result";
const INSTANCE: &str = "instance:branch-result";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-child-branch-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn open_store(root: &Path) -> Store {
    Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).expect("store opens")
}

fn identity(branch: &str, turn: &str) -> Identity {
    Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        SESSION,
        branch,
    )
    .with_turn(turn)
}

fn scope(branch: &str, turn: &str) -> ChildTurnScope {
    ChildTurnScope {
        session_id: SESSION.to_string(),
        branch_id: branch.to_string(),
        turn_id: turn.to_string(),
    }
}

fn seed_user(store: &Store, branch: &str, label: &str, text: &str) -> String {
    let blob = store.put_blob(text.as_bytes()).expect("blob");
    let turn = format!("turn:{label}");
    let identity = identity(branch, &turn);
    let payload = json!({
        "submissionId": format!("submission:{label}"),
        "acceptanceReceiptRef": format!("receipt:{label}"),
        "intentKind": "user_message",
        "sourceKind": "ui",
        "payloadDigest": pet_kernel::canonical::payload_digest(&json!({"text": text})).expect("digest"),
        "canonicalizationVersion": "g1-cjson-v1",
        "contentRef": {
            "blobId": format!("blob:{}", blob.digest),
            "digest": blob.digest,
            "totalBytes": blob.total_bytes,
            "preview": text.chars().take(40).collect::<String>(),
            "durability": "fsynced",
            "reachable": true,
        },
    });
    let written = store
        .append_events(vec![NewEvent::new(
            format!("event:{label}-user"),
            Category::UserIntent,
            &identity,
            payload,
        )])
        .expect("user event");
    let last = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    store
        .publish_through(SESSION, branch, last)
        .expect("publish user event");
    written[0].event_id.clone()
}

fn seed_child(store: &Store, task_id: &str, branch: &str, turn: &str, origin: Option<&str>) {
    store
        .record_turn_start(&identity(branch, turn), turn, None)
        .expect("turn recorded");
    store
        .task_record_spawn(TaskChildRow {
            task_id: task_id.to_string(),
            parent_turn_id: turn.to_string(),
            parent_session_id: SESSION.to_string(),
            child_session_id: format!("session:child:{task_id}"),
            workspace_mode: "read_only".to_string(),
            allowed_paths: Vec::new(),
            reserved_requests: 3,
            state: "running".to_string(),
            created_at: "2026-12-21T00:00:00.000Z".to_string(),
            updated_at: "2026-12-21T00:00:00.000Z".to_string(),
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
            detached: true,
            wall_clock_ms: None,
            tool_time_ms: None,
            origin: origin.map(str::to_string),
        })
        .expect("child recorded");
}

fn result_row(task_id: &str, turn: &str, revision: u64, summary: &str) -> TaskResultRow {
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
        requests_used: revision,
        recorded_at: "2026-12-21T00:01:00.000Z".to_string(),
        consumed_at: None,
        merge_committed_at: None,
        merge_claim_at: None,
    }
}

fn deliver_result(store: &Store, task_id: &str, turn: &str, revision: u64, summary: &str) {
    let at = "2026-12-21T00:01:00.000Z";
    store
        .task_settle_run(
            task_id,
            revision,
            "settled",
            result_row(task_id, turn, revision, summary),
            at,
        )
        .expect("settlement");
}

fn fork(
    store: &Store,
    parent_branch: &str,
    child_branch: &str,
    from_turn: &str,
    anchor: &str,
) -> String {
    let event_id = format!("event:fork-{}", child_branch.replace(':', "-"));
    let declared = store
        .record_branch_fork(BranchForkRequest::recall(
            &identity(parent_branch, from_turn),
            event_id.clone(),
            child_branch,
            from_turn,
            anchor,
        ))
        .expect("fork recorded");
    declared.declaration_event_id
}

fn unaccepted(store: &Store, branch: &str) -> Vec<(String, u64)> {
    store
        .task_results_unaccepted_in_scope(SESSION, branch)
        .expect("unaccepted in scope")
        .into_iter()
        .map(|row| (row.task_id, row.result_revision))
        .collect()
}

fn pending(store: &Store, branch: &str, turn: &str) -> Option<(String, Vec<String>)> {
    StoreChildResults::new(store.clone())
        .adopted_for_turn(&scope(branch, turn))
        .map(|adoption| (adoption.text, adoption.refs))
}

fn accept_result(store: &Store, branch: &str, turn: &str, refs: &[String]) {
    StoreChildResults::new(store.clone()).accepted(&scope(branch, turn), refs);
}

/// Appends one replayable consumption fact, as the served reply's batch does.
fn consume_receipt(store: &Store, branch: &str, turn: &str, receipt: &str) {
    let identity = identity(branch, turn);
    let written = store
        .append_events(vec![NewEvent::new(
            format!(
                "event:consumed-{}-{}",
                branch.replace(':', "-"),
                receipt.replace([':', '@'], "-")
            ),
            Category::Branch,
            &identity,
            json!({
                "kind": "async_consumed",
                "requestId": "request:test-1",
                "receipt": receipt,
            }),
        )])
        .expect("consumption fact");
    let last = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    store
        .publish_through(SESSION, branch, last)
        .expect("publish consumption fact");
}

fn reopen(root: &Path) -> Store {
    open_store(root)
}

#[test]
fn fork_cut_before_result_never_leaks_post_cut_result() {
    let root = temp_root("before-start");
    let store = open_store(&root);
    seed_user(&store, MAIN, "t0", "older turn");
    let anchor = seed_user(&store, MAIN, "t1", "child starts here");
    seed_child(&store, "task:cut", MAIN, "turn:t1", None);
    deliver_result(&store, "task:cut", "turn:t1", 1, "post-cut result");
    accept_result(&store, MAIN, "turn:t1", &["task:cut@1".to_string()]);
    fork(&store, MAIN, "branch:before", "turn:t1", &anchor);
    drop(store);
    let store = reopen(&root);

    assert!(
        unaccepted(&store, "branch:before").is_empty(),
        "a cut before start never borrows a later result"
    );
    assert!(pending(&store, "branch:before", "turn:t1").is_none());
    assert!(
        unaccepted(&store, MAIN).is_empty(),
        "main accepted its own result"
    );
}

#[test]
fn fork_cut_between_start_and_result_excludes_the_result() {
    let root = temp_root("start-result");
    let store = open_store(&root);
    seed_user(&store, MAIN, "t1", "child starts here");
    let anchor = seed_user(&store, MAIN, "t2", "between start and result");
    seed_child(&store, "task:cut", MAIN, "turn:t1", None);
    deliver_result(&store, "task:cut", "turn:t1", 1, "after the cut");
    accept_result(&store, MAIN, "turn:t1", &["task:cut@1".to_string()]);
    fork(&store, MAIN, "branch:between", "turn:t2", &anchor);
    drop(store);
    let store = reopen(&root);

    assert!(unaccepted(&store, "branch:between").is_empty());
    assert!(pending(&store, "branch:between", "turn:t2").is_none());
    assert!(unaccepted(&store, MAIN).is_empty());
}

#[test]
fn fork_cut_between_result_and_accept_shows_unaccepted_result_and_keeps_late_accept_on_main() {
    let root = temp_root("result-accept");
    let store = open_store(&root);
    seed_user(&store, MAIN, "t1", "turn start");
    seed_child(&store, "task:cut", MAIN, "turn:t1", None);
    deliver_result(
        &store,
        "task:cut",
        "turn:t1",
        1,
        "pre-cut unaccepted result",
    );
    let anchor = seed_user(&store, MAIN, "t2", "cut after result");
    fork(&store, MAIN, "branch:unaccepted", "turn:t2", &anchor);

    // The main branch accepts after the cut; that must not rewrite the child's cut history.
    accept_result(&store, MAIN, "turn:t1", &["task:cut@1".to_string()]);
    drop(store);
    let store = reopen(&root);

    let rows = unaccepted(&store, "branch:unaccepted");
    assert_eq!(
        rows,
        vec![("task:cut".to_string(), 1)],
        "pre-cut result is visible unaccepted in the child branch"
    );
    let (text, refs) = pending(&store, "branch:unaccepted", "turn:t3")
        .expect("child branch offers the inherited result");
    assert!(text.contains("pre-cut unaccepted result"));
    assert_eq!(refs, vec!["task:cut@1".to_string()]);
    assert!(
        unaccepted(&store, MAIN).is_empty(),
        "main's own acceptance stays on main"
    );

    accept_result(&store, "branch:unaccepted", "turn:t3", &refs);
    assert!(unaccepted(&store, "branch:unaccepted").is_empty());
    assert!(
        unaccepted(&store, MAIN).is_empty(),
        "accepting on the child does not touch main"
    );
}

#[test]
fn fork_cut_after_accept_replays_accepted_result_and_second_fork_follows_every_segment() {
    let root = temp_root("after-accept");
    let store = open_store(&root);
    seed_user(&store, MAIN, "t1", "turn start");
    seed_child(&store, "task:cut", MAIN, "turn:t1", None);
    deliver_result(&store, "task:cut", "turn:t1", 1, "accepted result");
    accept_result(&store, MAIN, "turn:t1", &["task:cut@1".to_string()]);
    let anchor_after_accept = seed_user(&store, MAIN, "t2", "cut after accept");
    fork(
        &store,
        MAIN,
        "branch:after",
        "turn:t2",
        &anchor_after_accept,
    );

    // Second fork: from branch:after, after its own user message and where it accepts nothing
    // new (the result was already accepted in the inherited prefix).
    let anchor_lineage = seed_user(&store, "branch:after", "t3", "second fork anchor");
    fork(
        &store,
        "branch:after",
        "branch:grand",
        "turn:t3",
        &anchor_lineage,
    );
    drop(store);
    let store = reopen(&root);

    assert!(
        unaccepted(&store, "branch:after").is_empty(),
        "accepted result is not offered again"
    );
    assert!(pending(&store, "branch:after", "turn:t2").is_none());
    assert!(
        unaccepted(&store, "branch:grand").is_empty(),
        "second fork inherits result + acceptance"
    );
    assert!(pending(&store, "branch:grand", "turn:t3").is_none());
}

#[test]
fn second_fork_replays_segments_that_mix_inherited_result_and_branch_local_acceptance() {
    let root = temp_root("second-fork");
    let store = open_store(&root);
    seed_user(&store, MAIN, "t1", "turn start");
    seed_child(&store, "task:cut", MAIN, "turn:t1", None);
    deliver_result(&store, "task:cut", "turn:t1", 1, "inherited result");
    let anchor = seed_user(&store, MAIN, "t2", "cut after result");
    fork(&store, MAIN, "branch:child", "turn:t2", &anchor);

    // The child branch sees the inherited result and accepts it on its own branch.
    let refs = pending(&store, "branch:child", "turn:t2")
        .expect("inherited result")
        .1;
    accept_result(&store, "branch:child", "turn:t2", &refs);
    let grand_anchor = seed_user(&store, "branch:child", "t3", "grandchild cut");
    fork(
        &store,
        "branch:child",
        "branch:grand-before",
        "turn:t3",
        &grand_anchor,
    );
    drop(store);
    let store = reopen(&root);

    assert!(unaccepted(&store, "branch:child").is_empty());
    assert!(
        unaccepted(&store, "branch:grand-before").is_empty(),
        "acceptance before the second cut is inherited"
    );
    assert!(pending(&store, "branch:grand-before", "turn:t3").is_none());
    assert_eq!(
        unaccepted(&store, MAIN),
        vec![("task:cut".to_string(), 1)],
        "acceptance on the child branch does not consume the main branch's result"
    );
}

#[test]
fn detached_late_result_is_pending_across_turn_and_restart() {
    let root = temp_root("detached-late");
    let store = open_store(&root);
    seed_user(&store, MAIN, "t1", "turn start");
    seed_child(&store, "task:late", MAIN, "turn:t1", None);
    store
        .record_turn_terminal("turn:t1", "delivered", "event:terminal")
        .expect("terminal");
    // Detached child settles after its parent turn has already ended.
    deliver_result(&store, "task:late", "turn:t1", 1, "late detached result");
    drop(store);
    let store = reopen(&root);

    assert_eq!(unaccepted(&store, MAIN), vec![("task:late".to_string(), 1)]);
    let (text, refs) = pending(&store, MAIN, "turn:next")
        .expect("late result reaches the next turn after restart");
    assert!(text.contains("late detached result"));
    assert_eq!(refs, vec!["task:late@1".to_string()]);
}

#[test]
fn resumed_child_two_revisions_keep_independent_acceptance_and_fork_cuts() {
    let root = temp_root("resume");
    let store = open_store(&root);
    seed_user(&store, MAIN, "t1", "turn start");
    seed_child(&store, "task:resume", MAIN, "turn:t1", None);
    deliver_result(&store, "task:resume", "turn:t1", 1, "revision one");
    accept_result(&store, MAIN, "turn:t1", &["task:resume@1".to_string()]);
    let anchor = seed_user(&store, MAIN, "t2", "cut after revision one");
    fork(&store, MAIN, "branch:rev1", "turn:t2", &anchor);

    let at = "2026-12-21T00:02:00.000Z";
    assert_eq!(
        store
            .task_begin_run("task:resume", 1, at)
            .expect("begin run"),
        Some(2)
    );
    deliver_result(&store, "task:resume", "turn:t1", 2, "revision two");
    drop(store);
    let store = reopen(&root);

    assert_eq!(
        unaccepted(&store, MAIN),
        vec![("task:resume".to_string(), 2)],
        "only revision two remains pending"
    );
    assert!(
        unaccepted(&store, "branch:rev1").is_empty(),
        "revision two after the cut does not leak; revision one was accepted"
    );
    assert!(pending(&store, "branch:rev1", "turn:t2").is_none());
    accept_result(&store, MAIN, "turn:t1", &["task:resume@2".to_string()]);
    assert!(unaccepted(&store, MAIN).is_empty());
}

#[test]
fn wrong_scope_and_wrong_revision_ack_change_no_consumable_state() {
    let root = temp_root("bad-ack");
    let store = open_store(&root);
    seed_user(&store, MAIN, "t1", "turn start");
    seed_child(&store, "task:ack", MAIN, "turn:t1", None);
    deliver_result(&store, "task:ack", "turn:t1", 1, "result awaiting ack");
    let anchor = seed_user(&store, MAIN, "t2", "fork anchor");
    fork(&store, MAIN, "branch:fork", "turn:t2", &anchor);

    // Wrong branch, wrong session, wrong revision/generation: nothing changes anywhere.
    accept_result(
        &store,
        "branch:other",
        "turn:t1",
        &["task:ack@1".to_string()],
    );
    accept_result(
        &store,
        "branch:fork",
        "turn:t2",
        &["task:ack@2".to_string()],
    );
    let mut wrong_session = scope(MAIN, "turn:t1");
    wrong_session.session_id = "session:other".to_string();
    StoreChildResults::new(store.clone()).accepted(&wrong_session, &["task:ack@1".to_string()]);
    accept_result(
        &store,
        MAIN,
        "turn:t1",
        &["task:ack@not-a-revision".to_string()],
    );

    assert_eq!(unaccepted(&store, MAIN), vec![("task:ack".to_string(), 1)]);
    assert_eq!(
        unaccepted(&store, "branch:fork"),
        vec![("task:ack".to_string(), 1)]
    );
    assert!(unaccepted(&store, "branch:other").is_empty());
}

#[test]
fn wrong_scope_and_generation_message_receipt_ack_change_no_consumable_state() {
    let root = temp_root("bad-message-ack");
    let store = open_store(&root);
    let child_branch = "branch:child";
    let child_identity = identity(child_branch, "turn:child");
    let messages = TaskMessages::new(store.clone());
    let fact = messages
        .guidance(&GuidanceRecord {
            sender: child_identity.clone(),
            identity: child_identity.clone(),
            task_id: "task:msg".to_string(),
            run_generation: 1,
            message: "guidance for generation one".to_string(),
            parent_turn_id: "turn:parent".to_string(),
            operation_id: Some("op:guidance".to_string()),
        })
        .expect("guidance written");
    let child_scope = ChildTurnScope {
        session_id: SESSION.to_string(),
        branch_id: child_branch.to_string(),
        turn_id: "turn:child".to_string(),
    };
    // Wrong generation on the right branch.
    accept_scope_receipt(
        &store,
        &child_scope,
        &format!("guidance:{}@2", fact.message_id),
        None,
    )
    .expect("wrong generation is not accepted");
    // Wrong branch scope.
    accept_scope_receipt(&store, &scope(MAIN, "turn:t1"), &fact.receipt, None)
        .expect("wrong scope is not accepted");

    let state = read_task_branch(&store, SESSION, child_branch).expect("child branch");
    assert_eq!(state.guidance.len(), 1);
    assert!(
        !state.guidance[0].accepted,
        "wrong scope/generation ack changed no consumable state"
    );
    let accepted_events = store
        .read_all_events(SESSION, child_branch)
        .expect("events")
        .into_iter()
        .filter(|event| event.payload["kind"].as_str() == Some("task_guidance_accepted"))
        .count();
    assert_eq!(accepted_events, 0);
}

#[test]
fn consumption_fact_filters_result_without_legacy_acceptance_and_survives_restart() {
    let root = temp_root("consumption-fact");
    let store = open_store(&root);
    seed_user(&store, MAIN, "t1", "turn start");
    seed_child(&store, "task:consume", MAIN, "turn:t1", None);
    deliver_result(
        &store,
        "task:consume",
        "turn:t1",
        1,
        "result consumed by reply",
    );
    assert_eq!(
        unaccepted(&store, MAIN),
        vec![("task:consume".to_string(), 1)]
    );

    consume_receipt(&store, MAIN, "turn:t1", "task:consume@1");
    assert!(
        unaccepted(&store, MAIN).is_empty(),
        "the consumption fact hides the result even with no legacy accepted event"
    );
    assert!(pending(&store, MAIN, "turn:t1").is_none());
    let accepted_events = store
        .read_all_events(SESSION, MAIN)
        .expect("events")
        .into_iter()
        .filter(|event| event.payload["kind"].as_str() == Some("task_result_accepted"))
        .count();
    assert_eq!(accepted_events, 0, "no legacy index event was needed");
    drop(store);

    let reopened = reopen(&root);
    assert!(unaccepted(&reopened, MAIN).is_empty());
    assert!(
        pending(&reopened, MAIN, "turn:next").is_none(),
        "the consumption fact replays after a restart"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn wrong_scope_and_wrong_revision_consumption_facts_change_no_consumable_state() {
    let root = temp_root("consumption-scope");
    let store = open_store(&root);
    seed_user(&store, MAIN, "t1", "turn start");
    seed_child(&store, "task:scope", MAIN, "turn:t1", None);
    deliver_result(&store, "task:scope", "turn:t1", 1, "unread result");

    consume_receipt(&store, "branch:other", "turn:t1", "task:scope@1");
    consume_receipt(&store, MAIN, "turn:t1", "task:scope@2");
    assert_eq!(
        unaccepted(&store, MAIN),
        vec![("task:scope".to_string(), 1)],
        "another branch or another revision never consumes this result"
    );
    let (text, refs) = pending(&store, MAIN, "turn:t1").expect("still offered");
    assert!(text.contains("unread result"));
    assert_eq!(refs, vec!["task:scope@1".to_string()]);

    consume_receipt(&store, MAIN, "turn:t1", "task:scope@1");
    drop(store);
    let reopened = reopen(&root);
    assert!(unaccepted(&reopened, MAIN).is_empty());
    assert!(pending(&reopened, MAIN, "turn:next").is_none());
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn wrong_scope_and_generation_consumption_facts_leave_messages_pending() {
    let root = temp_root("consumption-messages");
    let store = open_store(&root);
    let child_branch = "branch:child";
    let child = identity(child_branch, "turn:child");
    let messages = TaskMessages::new(store.clone());
    let guidance = messages
        .guidance(&GuidanceRecord {
            sender: child.clone(),
            identity: child.clone(),
            task_id: "task:msg".to_string(),
            run_generation: 1,
            message: "guidance that must stay pending".to_string(),
            parent_turn_id: "turn:parent".to_string(),
            operation_id: Some("op:guidance".to_string()),
        })
        .expect("guidance written");
    let response = messages
        .response(&ResponseRecord {
            sender: identity(MAIN, "turn:parent").clone(),
            identity: identity(MAIN, "turn:parent"),
            task_id: "task:msg".to_string(),
            run_generation: 1,
            response_kind: "finding".to_string(),
            summary: "finding that must stay pending".to_string(),
            message: "a finding that must stay pending".to_string(),
            parent_turn_id: "turn:parent".to_string(),
            operation_id: Some("op:response".to_string()),
        })
        .expect("response written");

    consume_receipt(&store, MAIN, "turn:child", &guidance.receipt);
    consume_receipt(
        &store,
        child_branch,
        "turn:child",
        &format!("guidance:{}@2", guidance.message_id),
    );
    assert!(
        read_task_branch(&store, SESSION, child_branch)
            .expect("child branch")
            .guidance
            .iter()
            .any(|fact| fact.receipt == guidance.receipt),
        "wrong scope or generation leaves the guidance fact in the lane"
    );
    let child_scope = ChildTurnScope {
        session_id: SESSION.to_string(),
        branch_id: child_branch.to_string(),
        turn_id: "turn:child".to_string(),
    };
    assert!(
        pet_harness::task_messages::message_projection(&store, &child_scope)
            .is_some_and(|adoption| adoption.text.contains("guidance that must stay pending")),
        "wrong scope or generation consumption does not hide guidance"
    );

    consume_receipt(&store, "branch:other", "turn:parent", &response.receipt);
    consume_receipt(
        &store,
        MAIN,
        "turn:parent",
        &format!("reply:{}@2", response.response_id),
    );
    let parent_scope = scope(MAIN, "turn:parent");
    assert!(
        pet_harness::task_messages::message_projection(&store, &parent_scope)
            .is_some_and(|adoption| adoption.text.contains("a finding that must stay pending")),
        "wrong scope or generation consumption does not hide a response"
    );

    consume_receipt(&store, child_branch, "turn:child", &guidance.receipt);
    consume_receipt(&store, MAIN, "turn:parent", &response.receipt);
    drop(messages);
    drop(store);
    let reopened = reopen(&root);
    assert!(
        pet_harness::task_messages::message_projection(&reopened, &child_scope).is_none(),
        "matching consumption hides guidance after restart"
    );
    assert!(
        pet_harness::task_messages::message_projection(&reopened, &parent_scope).is_none(),
        "matching consumption hides the response after restart"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn consumption_fact_obeys_fork_cuts() {
    let before_root = temp_root("consumption-fork-before");
    let store = open_store(&before_root);
    seed_user(&store, MAIN, "t1", "turn start");
    seed_child(&store, "task:forked", MAIN, "turn:t1", None);
    deliver_result(&store, "task:forked", "turn:t1", 1, "shared result");
    let before_consume = seed_user(&store, MAIN, "t2", "cut before consumption");
    fork(
        &store,
        MAIN,
        "branch:before-consume",
        "turn:t2",
        &before_consume,
    );
    consume_receipt(&store, MAIN, "turn:t1", "task:forked@1");
    drop(store);

    let reopened = reopen(&before_root);
    assert!(unaccepted(&reopened, MAIN).is_empty());
    assert!(
        pending(&reopened, MAIN, "turn:t2").is_none(),
        "the branch that consumed it never sees it again"
    );
    assert_eq!(
        unaccepted(&reopened, "branch:before-consume"),
        vec![("task:forked".to_string(), 1)],
        "a fork cut before the consumption fact still offers the inherited result"
    );
    assert!(
        pending(&reopened, "branch:before-consume", "turn:next").is_some(),
        "the pre-consumption branch carries the result"
    );
    drop(reopened);
    let _ = std::fs::remove_dir_all(&before_root);

    let after_root = temp_root("consumption-fork-after");
    let store = open_store(&after_root);
    seed_user(&store, MAIN, "t1", "turn start");
    seed_child(&store, "task:forked", MAIN, "turn:t1", None);
    deliver_result(&store, "task:forked", "turn:t1", 1, "consumed before fork");
    consume_receipt(&store, MAIN, "turn:t1", "task:forked@1");
    let after_consume = seed_user(&store, MAIN, "t3", "cut after consumption");
    fork(
        &store,
        MAIN,
        "branch:after-consume",
        "turn:t3",
        &after_consume,
    );
    drop(store);

    let reopened = reopen(&after_root);
    assert!(unaccepted(&reopened, MAIN).is_empty());
    assert!(
        unaccepted(&reopened, "branch:after-consume").is_empty(),
        "a fork cut after the consumption fact inherits it"
    );
    assert!(pending(&reopened, "branch:after-consume", "turn:next").is_none());
    let _ = std::fs::remove_dir_all(&after_root);
}
