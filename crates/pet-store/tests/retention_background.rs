//! Retention against the durable background / task-message lane facts.
//!
//! The policy window may collect conversation history, but a fact a reader has not
//! consumed yet is still owed: a terminal exec result, coordinator guidance, or a
//! subagent response has to survive the window until its acceptance record says it
//! was shown. An open run (a `background_started` with no terminal) likewise stays,
//! because a restart projects it as live work and retention must not erase the only
//! record that says a process is still owed a terminal.
//!
//! These tests drive the real store: they seed published lane facts under a settled
//! turn, run a real prune under a deliberately tiny window (cap 1, 60 s of age), and
//! then reopen the store to prove the projection still sees what it needs.

use std::path::{Path, PathBuf};

use pet_kernel::event::Category;
use pet_kernel::ids::Identity;
use pet_kernel::time::{format_rfc3339_millis, now_epoch_millis};
use pet_store::{NewEvent, RetentionPolicy, Store, StoreOptions};
use serde_json::{json, Value};

const LANE_KINDS: &[&str] = &[
    "background_started",
    "background_ended",
    "background_accepted",
    "task_guidance",
    "task_guidance_accepted",
    "task_response",
    "task_response_accepted",
];

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-retention-background-{label}-{}-{}",
        std::process::id(),
        now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("create temp root");
    root
}

fn open_with(root: &Path, policy: Option<RetentionPolicy>) -> Store {
    let mut options = StoreOptions::new(root, "profile:test", "instance:writer", 1);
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

/// A branch-lane record aged far past any small window.
fn lane_event(identity: &Identity, event_id: &str, payload: Value) -> NewEvent {
    let mut event = NewEvent::new(event_id, Category::Branch, identity, payload);
    event.recorded_at =
        format_rfc3339_millis(now_epoch_millis().saturating_sub(30 * 86_400 * 1000));
    event
}

fn started(identity: &Identity, task: &str, revision: u64) -> NewEvent {
    lane_event(
        identity,
        &format!("event:started-{task}-{revision}"),
        json!({
            "kind": "background_started",
            "taskId": task,
            "revision": revision,
            "program": "cmd /c sleep 1",
        }),
    )
}

fn ended(identity: &Identity, task: &str, revision: u64) -> NewEvent {
    lane_event(
        identity,
        &format!("event:ended-{task}-{revision}"),
        json!({
            "kind": "background_ended",
            "taskId": task,
            "revision": revision,
            "program": "cmd /c sleep 1",
            "status": "completed",
            "exitCode": 0,
            "stopReason": null,
            "stdoutRef": null,
            "stderrRef": null,
        }),
    )
}

fn accepted(identity: &Identity, task: &str, revision: u64) -> NewEvent {
    lane_event(
        identity,
        &format!("event:accepted-{task}-{revision}"),
        json!({
            "kind": "background_accepted",
            "taskId": task,
            "revision": revision,
        }),
    )
}

fn guidance(identity: &Identity, message_id: &str) -> NewEvent {
    lane_event(
        identity,
        &format!("event:guidance-{}", message_id.replace(':', "-")),
        json!({
            "kind": "task_guidance",
            "taskId": "bg-1",
            "runGeneration": 1,
            "messageId": message_id,
            "message": "please look at the failing test",
            "parentTurnId": "turn:parent",
            "sourceKind": "integration",
            "source": "coordinator",
        }),
    )
}

fn guidance_accepted(identity: &Identity, message_id: &str) -> NewEvent {
    lane_event(
        identity,
        &format!("event:guidance-accepted-{}", message_id.replace(':', "-")),
        json!({
            "kind": "task_guidance_accepted",
            "taskId": "bg-1",
            "runGeneration": 1,
            "messageId": message_id,
        }),
    )
}

fn response(identity: &Identity, response_id: &str) -> NewEvent {
    lane_event(
        identity,
        &format!("event:response-{}", response_id.replace(':', "-")),
        json!({
            "kind": "task_response",
            "taskId": "bg-1",
            "runGeneration": 1,
            "responseId": response_id,
            "responseKind": "finding",
            "summary": "found it",
            "message": "the failing assertion is off by one",
            "parentTurnId": "turn:parent",
            "sourceKind": "integration",
            "source": "subagent",
        }),
    )
}

fn response_accepted(identity: &Identity, response_id: &str) -> NewEvent {
    lane_event(
        identity,
        &format!("event:response-accepted-{}", response_id.replace(':', "-")),
        json!({
            "kind": "task_response_accepted",
            "taskId": "bg-1",
            "runGeneration": 1,
            "responseId": response_id,
        }),
    )
}

/// Appends one settled, published turn carrying `events`.
fn seed_settled_lane(
    store: &Store,
    session: &str,
    branch: &str,
    turn: &str,
    events: Vec<NewEvent>,
) {
    let identity = identity(session, branch, turn);
    store
        .record_turn_start(&identity, turn, Some("submission:lane"))
        .expect("turn start");
    store.append_events(events).expect("append lane facts");
    let high = store
        .durable_high_watermark(session, branch)
        .expect("watermark");
    store
        .publish_through(session, branch, high)
        .expect("publish");
    store
        .record_turn_terminal(turn, "completed", "event:terminal")
        .expect("settle");
}

/// Runs passes until the store says nothing eligible is left.
fn drain(store: &Store) -> u64 {
    let mut removed = 0;
    for _ in 0..20 {
        let outcome = store.prune().expect("prune");
        removed += outcome.pruned_rows;
        if !outcome.pending {
            break;
        }
    }
    removed
}

fn lane_facts(store: &Store, session: &str, branch: &str) -> Vec<Value> {
    store
        .branch_lane_events_in_lineage(session, branch, LANE_KINDS)
        .expect("lane read")
        .into_iter()
        .map(|event| event.payload)
        .collect()
}

fn kinds(facts: &[Value]) -> Vec<String> {
    facts
        .iter()
        .filter_map(|payload| payload["kind"].as_str().map(str::to_string))
        .collect()
}

/// An ordinary conversation record: the history the window is allowed to collect.
fn intent_event(identity: &Identity, event_id: &str) -> NewEvent {
    let mut event = NewEvent::new(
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
    );
    event.recorded_at =
        format_rfc3339_millis(now_epoch_millis().saturating_sub(30 * 86_400 * 1000));
    event
}

fn tiny_policy() -> RetentionPolicy {
    RetentionPolicy::from_limits(1, 60).with_rows_per_pass(100)
}

#[test]
fn an_unaccepted_exec_terminal_and_its_started_survive_prune_and_reopen() {
    let root = temp_root("exec");
    let store = open_with(&root, Some(tiny_policy()));
    let id = identity("session:s1", "branch:b1", "turn:t1");
    // The terminal carries a blob reference: it is the only record that names the
    // bytes, so collecting the record would also (correctly) collect the output.
    let output = store.put_blob(b"captured stdout").expect("put stdout");
    let mut terminal = ended(&id, "bg-1", 1);
    terminal.payload["stdoutRef"] = serde_json::to_value(&output).expect("blob ref");
    seed_settled_lane(
        &store,
        "session:s1",
        "branch:b1",
        "turn:t1",
        vec![started(&id, "bg-1", 1), terminal],
    );

    drain(&store);

    let facts = lane_facts(&store, "session:s1", "branch:b1");
    assert!(
        kinds(&facts).iter().any(|kind| kind == "background_ended"),
        "an unconsumed terminal must survive the window: {facts:?}"
    );
    let terminal = facts
        .iter()
        .find(|payload| payload["kind"] == "background_ended")
        .expect("terminal");
    assert_eq!(terminal["taskId"], "bg-1");
    assert_eq!(terminal["revision"], 1);
    assert_eq!(terminal["status"], "completed");
    assert!(
        store.blobs().exists(&output.digest),
        "the bytes the surviving terminal names are not collected"
    );

    drop(store);
    let store = open_with(&root, Some(tiny_policy()));
    let facts = lane_facts(&store, "session:s1", "branch:b1");
    assert!(
        kinds(&facts).iter().any(|kind| kind == "background_ended"),
        "a restart still projects the unconsumed terminal: {facts:?}"
    );
}

#[test]
fn unaccepted_guidance_and_response_survive_prune_and_reopen() {
    let root = temp_root("messages");
    let store = open_with(&root, Some(tiny_policy()));
    let id = identity("session:s1", "branch:b1", "turn:t1");
    seed_settled_lane(
        &store,
        "session:s1",
        "branch:b1",
        "turn:t1",
        vec![guidance(&id, "message:g1"), response(&id, "response:r1")],
    );

    drain(&store);

    let facts = lane_facts(&store, "session:s1", "branch:b1");
    assert!(
        kinds(&facts).iter().any(|kind| kind == "task_guidance"),
        "unconsumed guidance must survive: {facts:?}"
    );
    assert!(
        kinds(&facts).iter().any(|kind| kind == "task_response"),
        "unconsumed response must survive: {facts:?}"
    );

    drop(store);
    let store = open_with(&root, Some(tiny_policy()));
    let facts = lane_facts(&store, "session:s1", "branch:b1");
    let kinds = kinds(&facts);
    assert!(
        kinds.iter().any(|kind| kind == "task_guidance"),
        "{facts:?}"
    );
    assert!(
        kinds.iter().any(|kind| kind == "task_response"),
        "{facts:?}"
    );
}

#[test]
fn an_open_run_is_never_pruned() {
    let root = temp_root("open-run");
    let store = open_with(&root, Some(tiny_policy()));
    let id = identity("session:s1", "branch:b1", "turn:t1");
    seed_settled_lane(
        &store,
        "session:s1",
        "branch:b1",
        "turn:t1",
        vec![started(&id, "bg-7", 1)],
    );

    drain(&store);

    assert_eq!(
        lane_facts(&store, "session:s1", "branch:b1")
            .iter()
            .filter(|payload| payload["kind"] == "background_started")
            .count(),
        1,
        "a started record without a terminal is open work, not history"
    );

    drop(store);
    let store = open_with(&root, Some(tiny_policy()));
    assert_eq!(
        lane_facts(&store, "session:s1", "branch:b1")
            .iter()
            .filter(|payload| payload["kind"] == "background_started")
            .count(),
        1,
        "the open run is still visible after a reopen"
    );
}

#[test]
fn accepted_old_facts_outside_the_window_are_reclaimed() {
    let root = temp_root("accepted");
    let store = open_with(&root, Some(tiny_policy()));
    let id = identity("session:s1", "branch:b1", "turn:t1");
    seed_settled_lane(
        &store,
        "session:s1",
        "branch:b1",
        "turn:t1",
        vec![
            started(&id, "bg-2", 1),
            ended(&id, "bg-2", 1),
            accepted(&id, "bg-2", 1),
            guidance(&id, "message:g2"),
            guidance_accepted(&id, "message:g2"),
            response(&id, "response:r2"),
            response_accepted(&id, "response:r2"),
        ],
    );

    drain(&store);
    // A consumed pair accepts one extra pass: the fact leaves first, then the
    // acceptance marker that named it is eligible on its own.
    drain(&store);

    let facts = lane_facts(&store, "session:s1", "branch:b1");
    assert!(
        facts.is_empty(),
        "nothing consumed may be retained forever: {facts:?}"
    );
    assert_eq!(
        store
            .read_all_events("session:s1", "branch:b1")
            .expect("read")
            .len(),
        0,
        "the consumed facts and their markers are gone from the branch"
    );
}

#[test]
fn a_consumed_fact_leaves_while_an_unconsumed_one_on_the_same_branch_stays() {
    let root = temp_root("mixed");
    let store = open_with(&root, Some(tiny_policy()));
    let id = identity("session:s1", "branch:b1", "turn:t1");
    seed_settled_lane(
        &store,
        "session:s1",
        "branch:b1",
        "turn:t1",
        vec![
            guidance(&id, "message:old"),
            guidance_accepted(&id, "message:old"),
            guidance(&id, "message:new"),
        ],
    );

    drain(&store);
    drain(&store);

    let facts = lane_facts(&store, "session:s1", "branch:b1");
    assert_eq!(
        facts.len(),
        1,
        "exactly the unconsumed guidance stays: {facts:?}"
    );
    assert_eq!(facts[0]["kind"], "task_guidance");
    assert_eq!(facts[0]["messageId"], "message:new");
}

#[test]
fn a_started_record_may_leave_while_its_unconsumed_terminal_keeps_the_association() {
    let root = temp_root("started-pruned");
    let store = open_with(&root, Some(tiny_policy()));
    let id = identity("session:s1", "branch:b1", "turn:t1");
    seed_settled_lane(
        &store,
        "session:s1",
        "branch:b1",
        "turn:t1",
        vec![started(&id, "bg-3", 4), ended(&id, "bg-3", 4)],
    );

    drain(&store);

    let facts = lane_facts(&store, "session:s1", "branch:b1");
    assert_eq!(
        kinds(&facts),
        vec!["background_ended".to_string()],
        "the redundant started record may go; the owed terminal stays: {facts:?}"
    );
    let terminal = &facts[0];
    assert_eq!(terminal["taskId"], "bg-3");
    assert_eq!(terminal["revision"], 4);
    assert_eq!(
        terminal["program"], "cmd /c sleep 1",
        "the terminal restates what the started record named"
    );
    assert_eq!(terminal["status"], "completed");
}

#[test]
fn background_task_ids_are_allocated_monotonically_across_prune_and_reopen() {
    let root = temp_root("ids");
    let store = open_with(&root, Some(tiny_policy()));
    assert_eq!(
        store
            .background_task_id_high_watermark()
            .expect("watermark"),
        0,
        "a store that never handed out an id has a zero watermark"
    );
    assert_eq!(
        store
            .allocate_background_task_id()
            .expect("first allocation"),
        "bg-1"
    );

    // The only record that named bg-1 is collected by the window...
    let id = identity("session:s1", "branch:b1", "turn:t1");
    seed_settled_lane(
        &store,
        "session:s1",
        "branch:b1",
        "turn:t1",
        vec![
            started(&id, "bg-1", 1),
            ended(&id, "bg-1", 1),
            accepted(&id, "bg-1", 1),
        ],
    );
    drain(&store);
    drain(&store);
    assert!(
        lane_facts(&store, "session:s1", "branch:b1").is_empty(),
        "the consumed facts really left the log"
    );

    // ...and the next allocation still moves forward: an id is never handed out
    // twice, even when the record that used it is gone.
    assert_eq!(
        store
            .allocate_background_task_id()
            .expect("allocation after prune"),
        "bg-2"
    );

    drop(store);
    let store = open_with(&root, Some(tiny_policy()));
    assert_eq!(
        store
            .background_task_id_high_watermark()
            .expect("watermark"),
        2,
        "the counter survives a reopen"
    );
    assert_eq!(
        store
            .allocate_background_task_id()
            .expect("allocation after reopen"),
        "bg-3"
    );
}

#[test]
fn the_background_counter_starts_above_ids_the_log_already_holds() {
    let root = temp_root("ids-seed");
    let store = open_with(&root, None);
    let id = identity("session:s1", "branch:b1", "turn:t1");
    // A store written before the counter existed already names bg-12.
    seed_settled_lane(
        &store,
        "session:s1",
        "branch:b1",
        "turn:t1",
        vec![started(&id, "bg-12", 1)],
    );

    assert_eq!(
        store
            .background_task_id_high_watermark()
            .expect("watermark"),
        12,
        "the watermark is at least every id the log still names"
    );
    assert_eq!(
        store.allocate_background_task_id().expect("allocation"),
        "bg-13",
        "allocation starts above the observed ids instead of reusing one"
    );
}

#[test]
fn a_prune_raises_the_counter_above_ids_it_collects() {
    let root = temp_root("ids-prune-legacy");
    // A store written before the counter existed: its only trace of the id space is the
    // record itself.
    let store = open_with(&root, Some(tiny_policy()));
    let id = identity("session:s1", "branch:b1", "turn:t1");
    seed_settled_lane(
        &store,
        "session:s1",
        "branch:b1",
        "turn:t1",
        vec![
            started(&id, "bg-9", 1),
            ended(&id, "bg-9", 1),
            accepted(&id, "bg-9", 1),
        ],
    );
    assert_eq!(
        store
            .background_task_id_high_watermark()
            .expect("watermark"),
        9,
        "the log itself is the lower bound before the first prune"
    );

    drain(&store);
    drain(&store);
    assert!(
        lane_facts(&store, "session:s1", "branch:b1").is_empty(),
        "the consumed records left"
    );

    assert_eq!(
        store
            .background_task_id_high_watermark()
            .expect("watermark"),
        9,
        "collecting the record does not lower the counter it taught"
    );
    assert_eq!(
        store.allocate_background_task_id().expect("allocation"),
        "bg-10",
        "an id whose record was collected is not handed out again"
    );
}

#[test]
fn a_fact_that_sank_below_the_floor_is_reclaimed_once_it_is_consumed() {
    let root = temp_root("below-floor");
    let store = open_with(&root, Some(tiny_policy()));
    let id = identity("session:s1", "branch:b1", "turn:t1");
    let noise_a = intent_event(&id, "event:noise-a");
    let noise_b = intent_event(&id, "event:noise-b");
    seed_settled_lane(
        &store,
        "session:s1",
        "branch:b1",
        "turn:t1",
        vec![
            noise_a,
            started(&id, "bg-5", 1),
            ended(&id, "bg-5", 1),
            noise_b,
        ],
    );

    drain(&store);
    // The terminal is protected, so the pass walks the floor past it: the surviving
    // record is now below the floor.
    let facts = lane_facts(&store, "session:s1", "branch:b1");
    assert_eq!(
        kinds(&facts),
        vec!["background_ended".to_string()],
        "{facts:?}"
    );
    assert!(
        store
            .retention_floor("session:s1", "branch:b1")
            .expect("floor")
            > 3,
        "the floor moved past the protected record"
    );

    // Accepting it makes it ordinary consumed history. A rule that only looked above
    // the floor would strand it here forever.
    store
        .append_events(vec![accepted(&id, "bg-5", 1)])
        .expect("accept");
    let high = store
        .durable_high_watermark("session:s1", "branch:b1")
        .expect("watermark");
    store
        .publish_through("session:s1", "branch:b1", high)
        .expect("publish");

    drain(&store);
    drain(&store);
    assert!(
        lane_facts(&store, "session:s1", "branch:b1").is_empty(),
        "a consumed fact below the floor is still collectable"
    );
}

#[test]
fn concurrent_allocations_never_hand_out_the_same_id() {
    let root = temp_root("ids-concurrent");
    let store = open_with(&root, None);
    let mut handles = Vec::new();
    for _ in 0..4 {
        let store = store.clone();
        handles.push(std::thread::spawn(move || {
            (0..8)
                .map(|_| store.allocate_background_task_id().expect("allocation"))
                .collect::<Vec<_>>()
        }));
    }
    let mut numbers: Vec<u64> = handles
        .into_iter()
        .flat_map(|handle| handle.join().expect("thread"))
        .map(|id| {
            id.strip_prefix("bg-")
                .expect("a bg- id")
                .parse()
                .expect("a number")
        })
        .collect();
    numbers.sort_unstable();
    numbers.dedup();
    assert_eq!(
        numbers,
        (1..=32).collect::<Vec<u64>>(),
        "four threads reserving eight ids each took the whole range once"
    );
}

#[test]
fn an_exhausted_counter_refuses_instead_of_wrapping() {
    let root = temp_root("ids-exhausted");
    drop(open_with(&root, None));
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(&root)).expect("raw open");
    raw.execute(
        "INSERT INTO meta (key, value) VALUES ('background_task_id_high_watermark', ?1) \
         ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        [u64::MAX.to_string()],
    )
    .expect("seed the counter");
    drop(raw);

    let store = open_with(&root, None);
    assert!(store.allocate_background_task_id().is_err());
    assert_eq!(
        store
            .background_task_id_high_watermark()
            .expect("watermark"),
        u64::MAX,
        "a refused reservation leaves the counter where it was"
    );
}

#[test]
fn an_acceptance_on_a_fork_child_keeps_the_parent_fact_and_the_marker() {
    let root = temp_root("fork-accept");
    let store = open_with(&root, Some(tiny_policy()));
    let parent = identity("session:s1", "branch:parent", "turn:parent");
    let child = identity("session:s1", "branch:child", "turn:child");
    let anchor = intent_event(&parent, "event:anchor");
    let anchor_id = anchor.event_id.clone();
    seed_settled_lane(
        &store,
        "session:s1",
        "branch:parent",
        "turn:parent",
        vec![
            intent_event(&parent, "event:first"),
            anchor,
            guidance(&parent, "message:g9"),
            ended(&parent, "bg-4", 1),
        ],
    );
    store
        .record_branch_fork(pet_store::branch::BranchForkRequest::recall(
            &parent,
            "event:fork",
            &child.branch_id,
            "turn:parent",
            &anchor_id,
        ))
        .expect("fork");
    // The child consumes what it inherited: its acceptance lands on the child branch,
    // while the facts it accepts stay on the parent.
    seed_settled_lane(
        &store,
        "session:s1",
        "branch:child",
        "turn:child",
        vec![
            guidance_accepted(&child, "message:g9"),
            accepted(&child, "bg-4", 1),
        ],
    );

    drain(&store);
    drain(&store);

    let parent_facts = lane_facts(&store, "session:s1", "branch:parent");
    let parent_kinds = kinds(&parent_facts);
    assert!(
        parent_kinds.iter().any(|kind| kind == "task_guidance"),
        "the parent still owes the guidance to its own reader: {parent_facts:?}"
    );
    assert!(
        parent_kinds.iter().any(|kind| kind == "background_ended"),
        "the parent still owes the terminal to its own reader: {parent_facts:?}"
    );

    let child_facts = lane_facts(&store, "session:s1", "branch:child");
    let child_kinds = kinds(&child_facts);
    assert!(
        child_kinds
            .iter()
            .any(|kind| kind == "task_guidance_accepted"),
        "the child's acceptance keeps its lineage view consumed: {child_facts:?}"
    );
    assert!(
        child_kinds.iter().any(|kind| kind == "background_accepted"),
        "the child's acceptance keeps its lineage view consumed: {child_facts:?}"
    );
}

#[test]
fn an_ended_record_alone_still_raises_the_counter() {
    let root = temp_root("ids-ended-only");
    let store = open_with(&root, None);
    let id = identity("session:s1", "branch:b1", "turn:t1");
    // The started record was collected by an older build; the terminal is the only
    // evidence that bg-15 was used.
    seed_settled_lane(
        &store,
        "session:s1",
        "branch:b1",
        "turn:t1",
        vec![ended(&id, "bg-15", 1)],
    );

    assert_eq!(
        store
            .background_task_id_high_watermark()
            .expect("watermark"),
        15,
        "a terminal names the id even without its started record"
    );
    assert_eq!(
        store.allocate_background_task_id().expect("allocation"),
        "bg-16"
    );
}

#[test]
fn a_paired_marker_does_not_overflow_the_pass_budget() {
    let root = temp_root("paired-budget");
    // One row of budget: selecting a fact plus its marker removes two rows, which must
    // not underflow the remaining budget or panic the pass.
    let policy = RetentionPolicy::from_limits(1, 60).with_rows_per_pass(1);
    let store = open_with(&root, Some(policy));
    let id = identity("session:s1", "branch:b1", "turn:t1");
    seed_settled_lane(
        &store,
        "session:s1",
        "branch:b1",
        "turn:t1",
        vec![
            started(&id, "bg-6", 1),
            ended(&id, "bg-6", 1),
            accepted(&id, "bg-6", 1),
            guidance(&id, "message:g6"),
            guidance_accepted(&id, "message:g6"),
        ],
    );

    drain(&store);
    assert!(
        lane_facts(&store, "session:s1", "branch:b1").is_empty(),
        "every consumed row is collected across passes"
    );
}

fn consumed(identity: &Identity, receipt: &str) -> NewEvent {
    lane_event(
        identity,
        &format!("event:consumed-{}", receipt.replace([':', '@'], "-")),
        json!({
            "kind": "async_consumed",
            "requestId": "request:test-1",
            "receipt": receipt,
        }),
    )
}

#[test]
fn a_sparse_retained_sequence_reads_whole_and_by_real_visible_rows() {
    let root = temp_root("sparse-canonical");
    let policy = RetentionPolicy::from_limits(4, 60).with_rows_per_pass(1_000);
    let store = open_with(&root, Some(policy));
    let id = identity("session:s1", "branch:b1", "turn:t1");
    let mut events = vec![started(&id, "bg-1", 1)];
    for index in 0..99 {
        let mut event = intent_event(&id, &format!("event:noise-{index:03}"));
        event.recorded_at = format_rfc3339_millis(now_epoch_millis());
        events.push(event);
    }
    seed_settled_lane(&store, "session:s1", "branch:b1", "turn:t1", events);

    let outcome = store.prune().expect("prune");
    assert_eq!(outcome.pruned_rows, 96, "{outcome:?}");

    let sequences = |window| {
        store
            .canonical_history("session:s1", "branch:b1", window)
            .expect("canonical history")
            .events
            .into_iter()
            .map(|event| event.sequence)
            .collect::<Vec<_>>()
    };
    assert_eq!(
        sequences(0),
        vec![1, 98, 99, 100],
        "a full read starts at the segment's real retained_from, not last - count"
    );
    assert_eq!(
        sequences(4),
        vec![1, 98, 99, 100],
        "a window that covers every row still reads the sparse head"
    );
    let three = store
        .canonical_history("session:s1", "branch:b1", 3)
        .expect("windowed");
    assert_eq!(
        three
            .events
            .iter()
            .map(|event| event.sequence)
            .collect::<Vec<_>>(),
        vec![98, 99, 100]
    );
    assert!(three.truncated_before, "the older retained row is cut");

    let whole = store
        .canonical_history("session:s1", "branch:b1", 0)
        .expect("whole");
    let canonical_lane = whole
        .events
        .iter()
        .filter(|event| {
            event.category == Category::Branch
                && event.payload["kind"] == json!("background_started")
        })
        .map(|event| event.event_id.clone())
        .collect::<Vec<_>>();
    let lane = store
        .branch_lane_events_in_lineage("session:s1", "branch:b1", &["background_started"])
        .expect("lane read")
        .into_iter()
        .map(|event| event.event_id)
        .collect::<Vec<_>>();
    assert_eq!(
        canonical_lane, lane,
        "canonical and lane agree on the facts"
    );

    drop(store);
    let store = open_with(&root, Some(policy));
    assert_eq!(
        store
            .canonical_history("session:s1", "branch:b1", 0)
            .expect("reopened canonical")
            .events
            .iter()
            .map(|event| event.sequence)
            .collect::<Vec<_>>(),
        vec![1, 98, 99, 100]
    );
}

#[test]
fn an_orphan_start_keeps_its_child_consumption_markers_across_prune_and_reopen() {
    let root = temp_root("orphan-start-consume");
    let store = open_with(&root, Some(tiny_policy()));
    let parent = identity("session:s1", "branch:parent", "turn:parent");
    let child = identity("session:s1", "branch:child", "turn:child");
    let anchor = intent_event(&parent, "event:anchor");
    let anchor_id = anchor.event_id.clone();
    seed_settled_lane(
        &store,
        "session:s1",
        "branch:parent",
        "turn:parent",
        vec![
            started(&parent, "bg-1", 1),
            intent_event(&parent, "event:first"),
            anchor,
        ],
    );
    store
        .record_branch_fork(pet_store::branch::BranchForkRequest::recall(
            &parent,
            "event:fork",
            &child.branch_id,
            "turn:parent",
            &anchor_id,
        ))
        .expect("fork");
    seed_settled_lane(
        &store,
        "session:s1",
        "branch:child",
        "turn:child",
        vec![consumed(&child, "exec:bg-1@1"), accepted(&child, "bg-1", 1)],
    );

    drain(&store);

    let kinds = [
        "background_started",
        "background_accepted",
        "async_consumed",
    ];
    let child_events = store
        .branch_lane_events_in_lineage("session:s1", "branch:child", &kinds)
        .expect("child lane");
    let child_payloads: Vec<&str> = child_events
        .iter()
        .filter_map(|event| event.payload["kind"].as_str())
        .collect();
    assert!(
        child_payloads.contains(&"background_accepted"),
        "the child's acceptance stays while the parent start is the inherited fact: \
         {child_payloads:?}"
    );
    assert!(
        child_payloads.contains(&"async_consumed"),
        "the child's replayable consumption stays: {child_payloads:?}"
    );

    drop(store);
    let store = open_with(&root, Some(tiny_policy()));
    let child_events = store
        .branch_lane_events_in_lineage("session:s1", "branch:child", &kinds)
        .expect("reopened child lane");
    let child_payloads: Vec<&str> = child_events
        .iter()
        .filter_map(|event| event.payload["kind"].as_str())
        .collect();
    assert!(
        child_payloads.contains(&"background_accepted"),
        "{child_payloads:?}"
    );
    assert!(
        child_payloads.contains(&"async_consumed"),
        "{child_payloads:?}"
    );
}
