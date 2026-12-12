//! Retention of the event log: what a policy pass may remove, what it must keep,
//! and what has to still work after it ran and after the store was reopened.
//!
//! Every test drives the real SQLite store in a temporary profile root. The shapes
//! are adapted from dim's `crates/dim-agent-scheduler/tests/retention_flow.rs:111`
//! (seed past the cap, force one pass, read the store itself, assert the newest
//! records survive) and dsh's terminal-retention tests (busy/unknown work survives
//! arbitrarily many deadlines).
//!
//! The properties these pin, in the order they matter:
//!
//! 1. a settled, published, old record can go; a record a recovery still needs
//!    cannot — even when the cap says the branch is over its window;
//! 2. the floor is durable, so sequence numbers keep moving forward after a total
//!    prune and a reopened store does not call its own pruned head a corruption;
//! 3. a cursor below the floor is refused with the floor, never answered with an
//!    empty replay;
//! 4. blobs the pruned records were the only reference to are collected, and blobs a
//!    surviving record still points at are kept;
//! 5. one pass is bounded and says whether another is owed; a second pass over the
//!    same data removes nothing (idempotent).

use std::path::{Path, PathBuf};

use pet_kernel::event::Category;
use pet_kernel::ids::Identity;
use pet_kernel::time::{format_rfc3339_millis, now_epoch_millis};
use pet_store::{schema, NewEvent, RetentionPolicy, Store, StoreOptions};
use serde_json::json;

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-retention-{label}-{}-{}",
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

/// A record old enough that only an explicit window can keep it.
fn aged_event(identity: &Identity, name: &str, days_old: u64) -> NewEvent {
    let mut event = NewEvent::new(
        format!("event:{name}"),
        Category::UserIntent,
        identity,
        json!({
            "submissionId": "submission:s1",
            "acceptanceReceiptRef": "receipt:r1",
            "intentKind": "user_message",
            "sourceKind": "cli",
            "payloadDigest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
            "canonicalizationVersion": "g1-cjson-v1",
        }),
    );
    event.recorded_at = format_rfc3339_millis(
        now_epoch_millis().saturating_sub(u128::from(days_old) * 86_400 * 1000),
    );
    event
}

/// Seeds `count` published events under one turn and settles that turn.
fn seed_settled_branch(store: &Store, session: &str, branch: &str, turn: &str, count: usize) {
    let identity = identity(session, branch, turn);
    store
        .record_turn_start(&identity, turn, Some("submission:s1"))
        .expect("turn start");
    for index in 0..count {
        let name = format!("{}-{:04}", turn.trim_start_matches("turn:"), index);
        store
            .append_events(vec![aged_event(&identity, &name, 30)])
            .expect("append");
    }
    store
        .publish_through(
            session,
            branch,
            store
                .durable_high_watermark(session, branch)
                .expect("watermark"),
        )
        .expect("publish");
    store
        .record_turn_terminal(turn, "completed", "event:terminal")
        .expect("settle");
}

/// A `context_compaction` record shaped like the one the loop writes: the summary blob
/// plus the folded range. Context assembly reads the newest of these *by category*.
fn compaction_event(identity: &Identity, name: &str, summary: &pet_kernel::BlobRef) -> NewEvent {
    let mut event = NewEvent::new(
        format!("event:{name}"),
        Category::ContextCompaction,
        identity,
        json!({
            "contextRevision": 4,
            "cacheEpoch": "cache-epoch:retention",
            "reason": "budget",
            "summaryRef": serde_json::to_value(summary).expect("ref"),
            "eventRange": {"fromSequence": 1, "toSequence": 2},
            "losslessPointer": {"eventRangeStart": 1, "eventRangeEnd": 2},
            "splitsToolPair": false,
        }),
    );
    event.recorded_at =
        format_rfc3339_millis(now_epoch_millis().saturating_sub(30 * 86_400 * 1000));
    event
}

fn published_count(store: &Store, session: &str, branch: &str) -> usize {
    store
        .read_all_events(session, branch)
        .expect("read all")
        .len()
}

#[test]
fn a_policy_pass_keeps_the_newest_window_and_never_prunes_a_live_turn() {
    let root = temp_root("window");
    let policy = RetentionPolicy::from_limits(10, 365 * 86_400).with_rows_per_pass(1_000);
    let store = open_with(&root, Some(policy));

    // 14 settled records, then one turn that is still running with 3 records of its
    // own. A pass may only touch the first group.
    seed_settled_branch(&store, "session:s1", "branch:b1", "turn:old", 14);
    let live = identity("session:s1", "branch:b1", "turn:live");
    store
        .record_turn_start(&live, "turn:live", Some("submission:s2"))
        .expect("live turn start");
    for index in 0..3 {
        store
            .append_events(vec![aged_event(&live, &format!("live-{index:04}"), 30)])
            .expect("append live");
    }
    store
        .publish_through("session:s1", "branch:b1", 17)
        .expect("publish live");

    let outcome = store.prune().expect("prune");
    // 17 published records, cap 10: seven must go, and the seven oldest are all from
    // the settled turn. The live turn's three records are the three newest, so both
    // the cap rule and the live-turn rule leave them alone.
    assert_eq!(outcome.pruned_rows, 7, "{outcome:?}");
    assert!(!outcome.pending, "one pass drained the excess: {outcome:?}");
    assert_eq!(outcome.branches.len(), 1);
    assert_eq!(outcome.branches[0].floor_sequence, 7);
    assert!(outcome.audit_id > 0, "a prune is audited");

    let remaining = store
        .read_all_events("session:s1", "branch:b1")
        .expect("read");
    assert_eq!(remaining.len(), 10);
    let sequences: Vec<u64> = remaining.iter().map(|event| event.sequence).collect();
    assert_eq!(
        sequences,
        (8..=17).collect::<Vec<u64>>(),
        "the newest ten records of the branch survive"
    );
    assert!(
        remaining
            .iter()
            .filter(|event| event.identity.turn_id.as_deref() == Some("turn:live"))
            .count()
            == 3,
        "not one record of the running turn may be pruned"
    );
    assert_eq!(
        store
            .oldest_available("session:s1", "branch:b1")
            .expect("oldest"),
        8,
        "the floor moves the oldest servable sequence"
    );
}

#[test]
fn the_floor_survives_a_reopen_and_sequence_numbers_never_restart() {
    let root = temp_root("reopen");
    let policy = RetentionPolicy::from_limits(2, 365 * 86_400).with_rows_per_pass(1_000);
    {
        let store = open_with(&root, Some(policy));
        seed_settled_branch(&store, "session:s1", "branch:b1", "turn:old", 6);
        let outcome = store.prune().expect("prune");
        assert_eq!(outcome.pruned_rows, 4, "{outcome:?}");
        assert_eq!(
            store
                .oldest_available("session:s1", "branch:b1")
                .expect("oldest"),
            5
        );
    }
    // Reopening must not read the pruned head as mid-log corruption, and the next
    // append must continue above the floor instead of restarting at 1.
    let store = open_with(&root, Some(policy));
    assert!(
        store.recovery_report().gaps.is_empty(),
        "a pruned head is not a gap: {:?}",
        store.recovery_report().gaps
    );
    let identity = identity("session:s1", "branch:b1", "turn:next");
    let written = store
        .append_events(vec![aged_event(&identity, "next-0", 0)])
        .expect("append after reopen");
    assert_eq!(
        written[0].sequence, 7,
        "sequence continues from MAX(sequence), never from the surviving rows"
    );
}

#[test]
fn a_total_prune_of_a_branch_still_moves_sequence_forward() {
    let root = temp_root("total");
    // Cap of one plus a seven-day age window: every settled record older than seven
    // days is eligible, so the pass can leave nothing behind.
    let policy = RetentionPolicy::from_limits(1, 86_400).with_rows_per_pass(1_000);
    let store = open_with(&root, Some(policy));
    seed_settled_branch(&store, "session:s1", "branch:b1", "turn:t1", 3);

    let mut removed = 0;
    loop {
        let outcome = store.prune().expect("prune");
        removed += outcome.pruned_rows;
        if outcome.pruned_rows == 0 && !outcome.pending {
            break;
        }
        assert!(removed <= 3, "a bound of three records cannot lose more");
    }
    assert_eq!(
        removed, 3,
        "every settled record is past both the cap and the age"
    );
    assert_eq!(
        published_count(&store, "session:s1", "branch:b1"),
        0,
        "an empty branch is a legal end state"
    );
    let floor = store
        .retention_floor("session:s1", "branch:b1")
        .expect("floor");
    assert_eq!(floor, 3);
    assert_eq!(
        store
            .oldest_available("session:s1", "branch:b1")
            .expect("oldest"),
        4
    );

    let identity = identity("session:s1", "branch:b1", "turn:t2");
    let written = store
        .append_events(vec![aged_event(&identity, "after-empty", 0)])
        .expect("append");
    assert_eq!(
        written[0].sequence, 4,
        "a branch that was pruned empty must not hand out sequence 1 again"
    );
}

#[test]
fn an_unpublished_or_unsettled_record_is_never_eligible() {
    let root = temp_root("protected");
    let policy = RetentionPolicy::from_limits(1, 365 * 86_400).with_rows_per_pass(1_000);
    let store = open_with(&root, Some(policy));

    // One settled turn, published.
    seed_settled_branch(&store, "session:s1", "branch:b1", "turn:t1", 2);
    // One durable-but-unpublished record: it belongs to a commit in flight.
    let inflight = identity("session:s1", "branch:b1", "turn:t2");
    store
        .record_turn_start(&inflight, "turn:t2", Some("submission:s2"))
        .expect("start");
    store
        .append_events(vec![aged_event(&inflight, "inflight-0", 90)])
        .expect("append");

    let outcome = store.prune().expect("prune");
    // Two published records, cap of one: one deletion is owed, and only the settled
    // turn's oldest record may pay it. The durable-but-unpublished record (sequence 3)
    // and the live turn that owns it are never candidates.
    assert_eq!(
        outcome.pruned_rows, 1,
        "only the settled published record: {outcome:?}"
    );
    let sequences: Vec<u64> = store
        .read_all_events("session:s1", "branch:b1")
        .expect("read")
        .iter()
        .map(|event| event.sequence)
        .collect();
    assert_eq!(
        sequences,
        vec![2, 3],
        "the in-flight record and the live turn's protection both hold"
    );
    assert_eq!(
        store
            .retention_floor("session:s1", "branch:b1")
            .expect("floor"),
        1,
        "the floor names exactly what left"
    );
}

#[test]
fn prune_is_idempotent_and_a_store_without_a_policy_never_prunes() {
    let root = temp_root("idempotent");
    let policy = RetentionPolicy::from_limits(2, 365 * 86_400).with_rows_per_pass(1_000);
    let store = open_with(&root, Some(policy));
    seed_settled_branch(&store, "session:s1", "branch:b1", "turn:t1", 5);

    let first = store.prune().expect("prune");
    assert_eq!(first.pruned_rows, 3);
    let second = store.prune().expect("prune again");
    assert_eq!(
        second.pruned_rows, 0,
        "the same data cannot be pruned twice: {second:?}"
    );
    assert_eq!(
        second.audit_id, 0,
        "a pass that removed nothing writes no audit row"
    );

    // No declared window: retention is a promise the caller makes, not a default.
    let bare_root = temp_root("no-policy");
    let bare = open_with(&bare_root, None);
    seed_settled_branch(&bare, "session:s1", "branch:b1", "turn:t1", 5);
    let outcome = bare.prune().expect("prune without a policy");
    assert_eq!(outcome.pruned_rows, 0);
    assert_eq!(published_count(&bare, "session:s1", "branch:b1"), 5);
}

#[test]
fn a_bounded_pass_reports_the_rest_as_pending() {
    let root = temp_root("bounded");
    let policy = RetentionPolicy::from_limits(1, 365 * 86_400).with_rows_per_pass(2);
    let store = open_with(&root, Some(policy));
    seed_settled_branch(&store, "session:s1", "branch:b1", "turn:t1", 6);

    let first = store.prune().expect("first pass");
    assert_eq!(first.pruned_rows, 2, "the per-pass bound is respected");
    assert!(first.pending, "five records are still owed");

    let mut total = first.pruned_rows;
    for _ in 0..10 {
        let outcome = store.prune().expect("prune");
        total += outcome.pruned_rows;
        if !outcome.pending {
            break;
        }
    }
    assert_eq!(
        total, 5,
        "six records against a cap of one owe five deletions"
    );
    assert_eq!(published_count(&store, "session:s1", "branch:b1"), 1);
}

#[test]
fn a_blob_only_the_pruned_records_referenced_is_collected_and_a_shared_one_is_kept() {
    let root = temp_root("blob");
    let policy = RetentionPolicy::from_limits(1, 365 * 86_400).with_rows_per_pass(1_000);
    let store = open_with(&root, Some(policy));

    let shared = store.put_blob(b"shared bytes").expect("put shared");
    let doomed = store
        .put_blob(b"only the pruned record")
        .expect("put doomed");

    let settled = identity("session:s1", "branch:b1", "turn:t1");
    store
        .record_turn_start(&settled, "turn:t1", Some("submission:s1"))
        .expect("start");
    // Record 1 refers to the doomed blob, record 2 to the shared one...
    let mut first = aged_event(&settled, "with-doomed", 30);
    first.payload["outputRef"] = serde_json::to_value(&doomed).expect("ref");
    let mut second = aged_event(&settled, "with-shared", 30);
    second.payload["outputRef"] = serde_json::to_value(&shared).expect("ref");
    store.append_events(vec![first, second]).expect("append");
    store
        .publish_through("session:s1", "branch:b1", 2)
        .expect("publish");
    store
        .record_turn_terminal("turn:t1", "completed", "event:terminal")
        .expect("settle");

    // ...and a third record of a *different* settled turn also refers to the shared
    // one, so that digest must survive even though a pruned record named it.
    let other = identity("session:s1", "branch:b1", "turn:t2");
    store
        .record_turn_start(&other, "turn:t2", Some("submission:s2"))
        .expect("start other");
    let mut third = aged_event(&other, "with-shared-again", 0);
    third.payload["outputRef"] = serde_json::to_value(&shared).expect("ref");
    store.append_events(vec![third]).expect("append third");
    store
        .publish_through("session:s1", "branch:b1", 3)
        .expect("publish");
    store
        .record_turn_terminal("turn:t2", "completed", "event:terminal2")
        .expect("settle other");

    let outcome = store.prune().expect("prune");
    assert_eq!(outcome.pruned_rows, 2, "{outcome:?}");
    assert_eq!(
        outcome.pruned_blobs, 1,
        "exactly the unshared blob is collected"
    );
    assert!(
        !store.blobs().exists(&doomed.digest),
        "unreferenced bytes leave the disk"
    );
    assert!(
        store.blobs().exists(&shared.digest),
        "bytes a surviving record still points at are kept"
    );
}

#[test]
fn a_cursor_below_the_floor_is_told_the_floor_instead_of_an_empty_replay() {
    let root = temp_root("cursor");
    let policy = RetentionPolicy::from_limits(2, 365 * 86_400).with_rows_per_pass(1_000);
    let store = open_with(&root, Some(policy));
    seed_settled_branch(&store, "session:s1", "branch:b1", "turn:t1", 5);
    let outcome = store.prune().expect("prune");
    assert_eq!(outcome.pruned_rows, 3);

    // The ipc-v1 §8 refusal rule: `cursor + 1 < oldest` is expired, otherwise the
    // whole range is servable.
    let oldest = store
        .oldest_available("session:s1", "branch:b1")
        .expect("oldest");
    assert_eq!(oldest, 4);
    assert!(1 + 1 < oldest, "a cursor at 1 is below the floor");
    assert!(3 + 1 >= oldest, "a cursor at 3 is still inside the window");
    let servable = store
        .read_events("session:s1", "branch:b1", 4, 100)
        .expect("read from floor");
    assert_eq!(
        servable
            .iter()
            .map(|event| event.sequence)
            .collect::<Vec<_>>(),
        vec![4, 5],
        "exactly the retained range is servable"
    );
}

#[test]
fn the_newest_compaction_record_survives_the_prune_it_would_otherwise_be_eligible_for() {
    let root = temp_root("compaction");
    // Cap of one, so everything except the newest record is over the window.
    let policy = RetentionPolicy::from_limits(1, 365 * 86_400).with_rows_per_pass(100);
    let store = open_with(&root, Some(policy));
    let summary = store.put_blob(b"folded summary").expect("put summary");

    let identity = identity("session:s1", "branch:b1", "turn:t1");
    store
        .record_turn_start(&identity, "turn:t1", Some("submission:s1"))
        .expect("start");
    let mut events = vec![aged_event(&identity, "compaction-anchor", 30)];
    events.push(compaction_event(&identity, "compaction-1", &summary));
    for index in 0..4 {
        events.push(aged_event(&identity, &format!("after-{index}"), 30));
    }
    store.append_events(events).expect("append");
    let high = store
        .durable_high_watermark("session:s1", "branch:b1")
        .expect("wm");
    store
        .publish_through("session:s1", "branch:b1", high)
        .expect("publish");
    store
        .record_turn_terminal("turn:t1", "completed", "event:terminal")
        .expect("settle");

    let outcome = store.prune().expect("prune");
    assert!(outcome.pruned_rows > 0, "{outcome:?}");

    let remaining = store
        .read_all_events("session:s1", "branch:b1")
        .expect("read");
    let categories: Vec<&str> = remaining
        .iter()
        .map(|event| match event.category {
            Category::ContextCompaction => "context_compaction",
            _ => "other",
        })
        .collect();
    assert_eq!(
        categories
            .iter()
            .filter(|name| **name == "context_compaction")
            .count(),
        1,
        "the one record context assembly still reads by category must survive: {categories:?}"
    );
    // The record that carries the reference is what keeps the summary blob alive.
    assert!(
        store.blobs().exists(&summary.digest),
        "the summary the surviving record points at is not collected"
    );
    let latest = store
        .read_latest_event_of_category("session:s1", "branch:b1", Category::ContextCompaction)
        .expect("latest compaction")
        .expect("the assembly lookup still finds the record");
    assert_eq!(latest.payload["eventRange"]["toSequence"], 2);

    drop(store);
    let policy = RetentionPolicy::from_limits(2, 365 * 86_400).with_rows_per_pass(100);
    let store = open_with(&root, Some(policy));
    store
        .invalidate_history_memory(&identity, "clear")
        .expect("clear");
    seed_settled_branch(&store, "session:s1", "branch:b1", "turn:fresh", 3);
    assert!(store.prune().expect("prune after clear").pruned_rows > 0);
    let visible = store
        .canonical_history("session:s1", "branch:b1", 1)
        .expect("visible history");
    assert!(visible.earlier_compaction.is_none());
    assert_eq!(visible.events.len(), 1);
    assert_ne!(visible.events[0].category, Category::ContextCompaction);
    assert_eq!(
        visible.events[0].identity.turn_id.as_deref(),
        Some("turn:fresh")
    );
}

#[test]
fn retention_keeps_a_fork_declaration_on_a_parent_without_compaction() {
    let root = temp_root("fork-only-retention");
    let policy = RetentionPolicy::from_limits(3, 365 * 86_400).with_rows_per_pass(1000);
    let store = open_with(&root, Some(policy));
    seed_settled_branch(&store, "session:s1", "branch:parent", "turn:parent", 6);
    let before = store
        .read_all_events("session:s1", "branch:parent")
        .expect("parent events");
    let anchor = before
        .iter()
        .find(|event| {
            event.category == Category::UserIntent
                && event.identity.turn_id.as_deref() == Some("turn:parent")
                && event.sequence >= 2
        })
        .expect("non-first anchor")
        .clone();
    let anchor_sequence = anchor.sequence;
    store
        .record_branch_fork(pet_store::branch::BranchForkRequest::recall(
            &identity("session:s1", "branch:parent", "turn:parent"),
            "event:legacy-fork",
            "branch:child",
            "turn:parent",
            &anchor.event_id,
        ))
        .expect("fork declaration");
    store.prune().expect("retention pass");
    let fork = store
        .branch_fork("session:s1", "branch:child")
        .unwrap()
        .expect("fork authority");
    assert!(
        store
            .read_all_events("session:s1", "branch:parent")
            .unwrap()
            .iter()
            .any(|event| event.sequence == anchor_sequence && event.event_id == anchor.event_id),
        "the fork anchor itself is audit input to the declaration and must stay retained"
    );
    assert_eq!(fork.declaration_event_id, "event:legacy-fork");
    drop(store);
    let reopened = open_with(&root, Some(policy));
    assert!(reopened
        .branch_fork("session:s1", "branch:child")
        .unwrap()
        .is_some());
    drop(reopened);
    let _ = std::fs::remove_dir_all(root);
}

fn clear_fork_in_order(clear_first: bool) {
    let root = temp_root(if clear_first {
        "clear-then-fork"
    } else {
        "fork-then-clear"
    });
    let store = open_with(&root, None);
    let parent = identity("session:s1", "branch:parent", "turn:parent");
    let child = identity("session:s1", "branch:child", "turn:fresh");
    seed_settled_branch(&store, "session:s1", "branch:parent", "turn:old", 2);
    let old_clear = clear_first.then(|| store.invalidate_history_memory(&parent, "clear").unwrap());
    seed_settled_branch(&store, "session:s1", "branch:parent", "turn:parent", 2);
    let fork = store
        .record_branch_fork(pet_store::BranchForkRequest::recall(
            &parent,
            "event:fork",
            &child.branch_id,
            "turn:parent",
            "event:parent-0001",
        ))
        .unwrap();
    let fork_version = store
        .recall_history_version(&parent, fork.declaration_sequence)
        .unwrap();
    let expected_version = if let Some(clear) = old_clear {
        assert!(fork_version > clear["historyVersion"].as_u64().unwrap());
        clear["historyVersion"].as_u64().unwrap()
    } else {
        let first = store
            .invalidate_history_memory(&child, "clear")
            .expect("clear empty child");
        let second = store
            .invalidate_history_memory(&child, "clear")
            .expect("repeat clear");
        for ack in [&first, &second] {
            assert_eq!(ack["invalidated"], true);
            assert_eq!(ack["visibleThroughSequence"], 0);
            assert_eq!(
                ack["branchCoordinates"][&child.branch_id]["visibleThroughSequence"],
                0
            );
            assert!(!ack.as_object().unwrap().contains_key("alreadyEmpty"));
            assert!(
                ack["branchCoordinates"][&parent.branch_id]["historyVersion"]
                    .as_u64()
                    .unwrap()
                    > fork_version
            );
        }
        let parent_ack = store
            .invalidate_history_memory(&parent, "clear")
            .expect("clear from superseded parent");
        let head = &parent_ack["branchCoordinates"][&child.branch_id];
        assert_eq!(head["visibleThroughSequence"], 0);
        assert!(
            head["historyVersion"].as_u64().unwrap() > second["historyVersion"].as_u64().unwrap()
        );
        head["historyVersion"].as_u64().unwrap()
    };
    let (events, high, cutoff, version) = store
        .read_current_history_snapshot(&child, 1, u32::MAX)
        .unwrap();
    assert!(events.is_empty());
    assert_eq!((high, cutoff, version), (0, 0, expected_version));
    seed_settled_branch(&store, "session:s1", "branch:child", "turn:fresh", 2);
    seed_settled_branch(&store, "session:s1", "branch:parent", "turn:late-parent", 2);
    let (events, high, cutoff, version) = store
        .read_current_history_snapshot(&child, 1, u32::MAX)
        .unwrap();
    assert_eq!((high, cutoff, version), (2, 0, expected_version));
    assert_eq!(
        events
            .iter()
            .map(|event| event.event_id.as_str())
            .collect::<Vec<_>>(),
        ["event:fresh-0000", "event:fresh-0001"]
    );
    assert_eq!(
        store.current_history_head(&parent).unwrap().as_deref(),
        Some(child.branch_id.as_str())
    );
    assert!(store
        .read_current_history_events(&parent, 1, u32::MAX)
        .unwrap()
        .is_empty());
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn clear_after_fork_has_an_idempotent_zero_coordinate() {
    clear_fork_in_order(false);
}

#[test]
fn clear_before_fork_preserves_the_new_suffix_and_supersedes_the_parent() {
    clear_fork_in_order(true);
}

#[test]
fn a_fork_child_pruned_before_clear_is_not_a_zero_event_child() {
    let root = temp_root("pruned-child-coordinate");
    let policy = RetentionPolicy::from_limits(1, 60).with_rows_per_pass(100);
    let store = open_with(&root, Some(policy));
    let parent = identity("session:s1", "branch:parent", "turn:parent");
    let child = identity("session:s1", "branch:child", "turn:child");
    seed_settled_branch(&store, "session:s1", "branch:parent", "turn:parent", 2);
    store
        .record_branch_fork(pet_store::BranchForkRequest::recall(
            &parent,
            "event:fork",
            &child.branch_id,
            "turn:parent",
            "event:parent-0001",
        ))
        .unwrap();
    seed_settled_branch(&store, "session:s1", "branch:child", "turn:child", 2);
    store.prune().unwrap();
    assert_eq!(
        store
            .retention_floor(&child.session_id, &child.branch_id)
            .unwrap(),
        2
    );
    assert_eq!(
        published_count(&store, &child.session_id, &child.branch_id),
        0
    );
    assert!(store.invalidate_history_memory(&child, "clear").is_err());
    assert!(store.invalidate_history_memory(&parent, "clear").is_err());
    assert!(store
        .audit_log(100)
        .unwrap()
        .iter()
        .all(|row| row.kind != "history_memory_invalidated"));
    store.audit("history_memory_invalidated", json!({
        "sessionId": parent.session_id, "profileId": parent.profile_id, "backendId": parent.backend_id,
        "throughRowId": 3, "mode": "clear", "branchCutoffs": { (&parent.branch_id): 3 },
    })).unwrap();
    assert!(store
        .read_current_history_snapshot(&child, 1, u32::MAX)
        .is_err());
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn an_ambiguous_fork_cannot_prove_a_zero_coordinate() {
    let root = temp_root("ambiguous-clear-coordinate");
    let store = open_with(&root, None);
    let parent = identity("session:s1", "branch:parent", "turn:parent");
    let child = identity("session:s1", "branch:child", "turn:child");
    seed_settled_branch(&store, "session:s1", "branch:parent", "turn:parent", 2);
    let fork = store
        .record_branch_fork(pet_store::BranchForkRequest::recall(
            &parent,
            "event:fork",
            &child.branch_id,
            "turn:parent",
            "event:parent-0001",
        ))
        .unwrap();
    let declaration = store
        .event_by_id(&fork.declaration_event_id)
        .unwrap()
        .unwrap();
    let competing = store
        .append_events(vec![NewEvent::new(
            "event:competing-fork",
            Category::Branch,
            &parent,
            declaration.payload,
        )])
        .unwrap();
    store
        .publish_through(&parent.session_id, &parent.branch_id, competing[0].sequence)
        .unwrap();
    assert!(store.invalidate_history_memory(&child, "clear").is_err());
    assert!(store
        .audit_log(100)
        .unwrap()
        .iter()
        .all(|row| row.kind != "history_memory_invalidated"));
    assert!(store
        .read_current_history_snapshot(&parent, 1, u32::MAX)
        .is_err());
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn a_present_but_unreadable_child_coordinate_is_not_a_missing_key() {
    let root = temp_root("unreadable-clear-coordinate");
    let store = open_with(&root, None);
    let parent = identity("session:s1", "branch:parent", "turn:parent");
    let child = identity("session:s1", "branch:child", "turn:child");
    seed_settled_branch(&store, "session:s1", "branch:parent", "turn:parent", 2);
    store
        .record_branch_fork(pet_store::BranchForkRequest::recall(
            &parent,
            "event:fork",
            &child.branch_id,
            "turn:parent",
            "event:parent-0001",
        ))
        .unwrap();
    for (watermark, coordinate) in [
        (json!(3), json!(null)),
        (json!("3"), json!(0)),
        (json!(3), json!(u64::MAX)),
    ] {
        store.audit("history_memory_invalidated", json!({
            "sessionId": child.session_id, "profileId": child.profile_id, "backendId": child.backend_id,
            "throughRowId": watermark, "mode": "clear", "branchCutoffs": { (&child.branch_id): coordinate },
        })).unwrap();
        assert!(store
            .read_current_history_snapshot(&child, 1, u32::MAX)
            .is_err());
    }
    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn the_audit_row_says_what_the_policy_removed() {
    let root = temp_root("audit");
    let policy = RetentionPolicy::from_limits(1, 365 * 86_400).with_rows_per_pass(1_000);
    let store = open_with(&root, Some(policy));
    seed_settled_branch(&store, "session:s1", "branch:b1", "turn:t1", 4);
    let outcome = store.prune().expect("prune");
    assert!(outcome.audit_id > 0);

    let log = store.audit_log(10).expect("audit log");
    let entry = log
        .iter()
        .find(|entry| entry.kind == pet_store::retention::PRUNE_AUDIT_KIND)
        .expect("a prune leaves an audit entry");
    // One audit row per branch, written in the same transaction as its delete: the
    // floor can never be missing while the rows are already gone.
    assert_eq!(entry.detail["prunedRows"], 3);
    assert_eq!(entry.detail["policy"]["retentionEvents"], 1);
    assert_eq!(entry.detail["floorSequence"], 3);
    assert_eq!(entry.detail["sessionId"], "session:s1");
    assert_eq!(entry.detail["branchId"], "branch:b1");
    assert_eq!(entry.detail["reason"], "policy_retention");

    // The floor row keeps the policy that produced it, so a reader can explain the
    // window without guessing which build wrote it.
    let format_path = root.join(schema::DB_FILE);
    assert!(format_path.is_file());
}

#[test]
fn a_pruned_event_takes_its_import_mapping_row_with_it() {
    use pet_store::{ImportBatch, ImportDisposition, ImportEventSpec, ImportRecordSpec};

    let root = temp_root("import-map");
    let policy = RetentionPolicy::from_limits(1, 365 * 86_400).with_rows_per_pass(100);
    let store = open_with(&root, Some(policy));

    // The import ledger is a *mapping* from a legacy record to an event. A mapping row
    // whose target has been pruned would point at nothing, so it leaves with the event
    // (while the receipt/turn provenance columns stay: they name what happened).
    let identity = identity("session:s1", "branch:b1", "turn:imp");
    let mut events = Vec::new();
    for index in 0..2u32 {
        events.push((
            index,
            ImportEventSpec {
                event_id: format!("event:imp-{index}"),
                category: Category::UserIntent,
                identity: identity.clone(),
                payload: json!({
                    "submissionId": format!("submission:imp-{index}"),
                    "acceptanceReceiptRef": format!("receipt:imp-{index}"),
                    "intentKind": "user_message",
                    "sourceKind": "cli",
                    "payloadDigest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
                    "canonicalizationVersion": "g1-cjson-v1",
                }),
                recorded_at: format_rfc3339_millis(
                    now_epoch_millis().saturating_sub(30 * 86_400 * 1000),
                ),
            },
        ));
    }
    let batch = ImportBatch {
        bundle_id: "bundle:retention".to_string(),
        manifest_digest: "sha256:1111111111111111111111111111111111111111111111111111111111111111"
            .to_string(),
        tree_digest: "sha256:2222222222222222222222222222222222222222222222222222222222222222"
            .to_string(),
        mapping_version: "g1-legacy-v1".to_string(),
        format_version: 1,
        source_name: Some("legacy".to_string()),
        generated_at: None,
        records: vec![ImportRecordSpec {
            record_id: "record:one".to_string(),
            kind: "message".to_string(),
            disposition: ImportDisposition::Imported,
            reason: None,
            wire_count: 2,
            source_file: None,
            source_digest: None,
            events,
        }],
    };
    let outcome = store.import_bundle(batch).expect("import");
    assert_eq!(outcome.events_written, 2, "{outcome:?}");
    let high = store
        .durable_high_watermark("session:s1", "branch:b1")
        .expect("wm");
    store
        .publish_through("session:s1", "branch:b1", high)
        .expect("publish");
    let before = store
        .imported_event_map("bundle:retention")
        .expect("map before");
    assert_eq!(before.len(), 2);

    // A policy pass with a window of one deletes the older imported event: a mapping
    // row must not outlive its target.
    let pruned = store.prune().expect("prune");
    assert_eq!(pruned.pruned_rows, 1, "{pruned:?}");
    assert_eq!(pruned.pruned_import_refs, 1, "{pruned:?}");
    let after = store
        .imported_event_map("bundle:retention")
        .expect("map after");
    assert_eq!(
        after.len(),
        1,
        "the mapping of the pruned event left with it: {after:?}"
    );
    assert_eq!(
        after[0].sequence,
        store
            .read_all_events("session:s1", "branch:b1")
            .expect("read")
            .first()
            .map(|event| event.sequence)
            .unwrap_or(0),
        "the surviving mapping row still names a real event"
    );
}

#[test]
fn the_watermark_a_reader_sees_matches_the_sequences_the_pass_deleted() {
    let root = temp_root("watermark");
    let policy = RetentionPolicy::from_limits(2, 365 * 86_400).with_rows_per_pass(1_000);
    let store = open_with(&root, Some(policy));
    seed_settled_branch(&store, "session:s1", "branch:b1", "turn:t1", 6);

    let outcome = store.prune().expect("prune");
    assert_eq!(outcome.pruned_rows, 4, "{outcome:?}");
    assert_eq!(outcome.branches[0].floor_sequence, 4);

    // What really left: sequences 1..=4 are gone from the branch, 5 and 6 survive.
    let surviving: Vec<u64> = store
        .read_all_events("session:s1", "branch:b1")
        .expect("read")
        .iter()
        .map(|event| event.sequence)
        .collect();
    assert_eq!(
        surviving,
        vec![5, 6],
        "the newest two records are the window"
    );

    // A connection that is not the writer still gets the watermark, and every number
    // in it names what the pass actually removed rather than a promise about it.
    let reader = rusqlite::Connection::open(schema::db_path(&root)).expect("raw reader");
    let watermark = pet_store::retention::read_watermark(&reader, "session:s1", "branch:b1")
        .expect("watermark")
        .expect("the branch was pruned, so it has a watermark");
    assert_eq!(watermark.session_id, "session:s1");
    assert_eq!(watermark.branch_id, "branch:b1");
    assert_eq!(
        watermark.floor_sequence, outcome.branches[0].floor_sequence,
        "the watermark is the floor the pass reported: {watermark:?}"
    );
    assert_eq!(watermark.total_pruned_rows, outcome.pruned_rows);
    assert_eq!(watermark.audit_id, outcome.audit_id, "{watermark:?}");
    assert_eq!(watermark.policy["retentionEvents"], 2, "{watermark:?}");
    assert!(
        !watermark.pruned_at.is_empty(),
        "a watermark says when it was set"
    );
    for sequence in 1..=watermark.floor_sequence {
        assert!(
            !surviving.contains(&sequence),
            "the watermark claims sequence {sequence} left, and it did: {surviving:?}"
        );
    }
    assert_eq!(
        watermark.floor_sequence + 1,
        surviving[0],
        "the first sequence still servable is the watermark plus one"
    );

    // A pass that removes nothing leaves no floor row behind, so the watermark must
    // not move and must not count the same rows twice.
    let second = store.prune().expect("prune again");
    assert_eq!(second.pruned_rows, 0, "{second:?}");
    assert!(!second.pending, "{second:?}");
    let again = pet_store::retention::read_watermark(&reader, "session:s1", "branch:b1")
        .expect("watermark")
        .expect("still pruned");
    assert_eq!(again, watermark, "a no-op pass must not move the watermark");

    let never = pet_store::retention::read_watermark(&reader, "session:s1", "branch:other")
        .expect("watermark");
    assert!(
        never.is_none(),
        "a branch that was never pruned has no watermark: {never:?}"
    );
}

#[test]
fn journal_pruning_does_not_remove_published_schedule_receipts() {
    let root = temp_root("schedule-projection");
    let store = open_with(&root, Some(RetentionPolicy::from_limits(1, 1)));
    let origin = json!({"profileId":"profile:test", "backendId":"backend:local-harness",
        "workspaceId":"workspace:one", "sessionId":"session:s", "branchId":"branch:b",
        "turnId":"turn:old", "operationId":"operation:create"});
    let now = format_rfc3339_millis(now_epoch_millis());
    let token = "a".repeat(64);
    let task = "c".repeat(32);
    assert!(store
        .bind_schedule_receipt(
            token.clone(),
            serde_json::from_value(origin.clone()).unwrap(),
            now.clone()
        )
        .unwrap());
    let event = pet_kernel::canonical::payload_digest(&json!([
        "schedule-receipt-v1",
        origin,
        "product:test",
        task,
        "created",
        ""
    ]))
    .unwrap();
    let row = json!({"sourceEventId": &event[7..], "taskId": task, "occurrenceKey": "", "phase": "created",
        "origin":origin, "productId":"product:test", "plannedAt":now, "recordedAt":now, "status":"created", "code":""});
    assert_eq!(
        store
            .publish_schedule_receipt(token, serde_json::from_value(row).unwrap())
            .unwrap(),
        "accepted"
    );
    seed_settled_branch(&store, "session:s", "branch:b", "turn:old", 3);
    seed_settled_branch(&store, "session:s", "branch:b", "turn:new", 1);
    store.prune().unwrap();
    let db = rusqlite::Connection::open_with_flags(
        schema::db_path(&root),
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
    )
    .unwrap();
    assert_eq!(
        db.query_row(
            "SELECT count(*) FROM events WHERE turn_id='turn:old'",
            [],
            |r| r.get::<_, u32>(0)
        )
        .unwrap(),
        0
    );
    assert_eq!(
        db.query_row(
            "SELECT status FROM schedule_receipt WHERE source_event_id=?1",
            [&event[7..]],
            |r| r.get::<_, String>(0)
        )
        .unwrap(),
        "created"
    );
}
