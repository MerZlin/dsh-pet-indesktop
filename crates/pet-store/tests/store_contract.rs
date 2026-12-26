//! Store contract tests: acceptance lifecycle, the durable→published ladder,
//! the lease, the format gate, and the four corruption shapes.
//!
//! Every test drives the real SQLite store in a temporary profile root; nothing
//! is mocked. Where a test needs damage it damages real bytes on disk.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::Duration;

use pet_kernel::canonical::payload_digest;
use pet_kernel::event::{Category, Stage};
use pet_kernel::ids::{DedupKey, Identity};
use pet_kernel::ports::AcceptOutcome;
use pet_kernel::{BlobRef, EventEnvelope, FsyncScope};
use pet_store::{
    schema, NewEvent, PendingSteeringSave, RetentionPolicy, SteeringReceiptAppend, Store,
    StoreError, StoreOptions,
};
use serde_json::json;

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-store-test-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("create temp root");
    root
}

fn open(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root,
        "profile:test",
        "instance:writer",
        1,
    ))
    .expect("store opens")
}

fn identity(session: &str, branch: &str) -> Identity {
    Identity::new(
        "profile:test",
        "instance:writer",
        1,
        "backend:local-harness",
        session,
        branch,
    )
}

fn dedup(session: &str, branch: &str, submission: &str) -> DedupKey {
    DedupKey::from_identity(&identity(session, branch).with_turn("turn:t0"), submission)
}

fn user_intent_event(
    identity: &Identity,
    submission_id: &str,
    receipt_id: &str,
    text: &str,
) -> NewEvent {
    let digest = payload_digest(&json!({"text": text})).expect("digest");
    NewEvent::new(
        format!("event:{}", submission_id.replace("submission:", "")),
        Category::UserIntent,
        identity,
        json!({
            "submissionId": submission_id,
            "acceptanceReceiptRef": receipt_id,
            "intentKind": "user_message",
            "sourceKind": "cli",
            "payloadDigest": digest,
            "canonicalizationVersion": "g1-cjson-v1",
        }),
    )
}

fn steering_state_event(
    identity: &Identity,
    submission_id: &str,
    status: &str,
    reason: Option<&str>,
) -> NewEvent {
    NewEvent::new(
        format!(
            "event:{}-{status}",
            submission_id.replace("submission:", "")
        ),
        Category::SteeringReceipt,
        identity,
        json!({
            "submissionId": submission_id,
            "acceptedAt": "2026-01-01T00:00:00.000Z",
            "targetTurnId": identity.turn_id,
            "status": status,
            "reason": reason,
        }),
    )
}

/// Writes the two events a steering admission commits together: the intent and the
/// `accepted` receipt. Everything before a terminal state, and nothing after it.
fn admitted_steering(store: &Store, identity: &Identity, submission_id: &str, receipt_id: &str) {
    let key = DedupKey::from_identity(identity, submission_id);
    store
        .accept_submission(&key, &json!({"text": "steer"}), receipt_id, None)
        .expect("accept steering");
    let mut intent = user_intent_event(identity, submission_id, receipt_id, "steer");
    intent.payload["intentKind"] = json!("steering");
    store
        .append_admitted_intent_with_events(
            intent,
            vec![steering_state_event(
                identity,
                submission_id,
                "accepted",
                None,
            )],
        )
        .expect("admit steering");
}

fn model_message_event(identity: &Identity, request: &str, text: &str) -> NewEvent {
    NewEvent::new(
        format!("event:msg-{}", request.replace("request:", "")),
        Category::ModelMessage,
        identity,
        json!({
            "requestId": request,
            "providerId": "test",
            "modelId": "test-model",
            "finishReason": "stop",
            "blocks": [{"kind": "text", "text": text}],
        }),
    )
}

/// Writes `count` model messages to one branch in a single batch.
fn append_messages(store: &Store, identity: &Identity, prefix: &str, count: u64) {
    let batch: Vec<NewEvent> = (1..=count)
        .map(|index| {
            model_message_event(
                identity,
                &format!("request:{prefix}{index}"),
                &format!("{prefix}{index}"),
            )
        })
        .collect();
    store.append_events(batch).expect("append messages");
}

#[test]
fn wal_and_full_are_in_force_and_verified() {
    let root = temp_root("pragmas");
    let store = open(&root);
    assert_eq!(
        store.journal_mode().expect("journal mode").to_lowercase(),
        "wal"
    );
    assert_eq!(store.synchronous().expect("synchronous"), "FULL");
    assert_eq!(store.format_version(), 1);
    assert_eq!(
        store.recovery_report().fsync_scope,
        FsyncScope::ProcessKill,
        "kill-level evidence only: the report must not claim power-loss scope"
    );
    assert!(root.join(schema::FORMAT_FILE).is_file());
    let format = std::fs::read_to_string(root.join(schema::FORMAT_FILE)).expect("format sidecar");
    assert!(format.contains("\"formatVersion\": 1"), "{format}");
    assert!(format.contains("\"minReaderVersion\": 1"), "{format}");
}

#[test]
fn acceptance_is_idempotent_and_conflicts_keep_the_original() {
    let root = temp_root("accept");
    let store = open(&root);
    let key = dedup("session:s1", "branch:b1", "submission:sub1");
    let payload = json!({"text": "write the file"});

    let first = store
        .accept_submission(&key, &payload, "receipt:r1", None)
        .expect("first accept");
    let AcceptOutcome::New(receipt) = &first else {
        panic!("first acceptance must be new: {first:?}");
    };
    assert_eq!(receipt.accepted_sequence, 1);
    assert_eq!(receipt.status, "accepted");
    assert_eq!(
        receipt.payload_digest,
        payload_digest(&payload).expect("digest")
    );

    let second = store
        .accept_submission(&key, &payload, "receipt:r2", None)
        .expect("second accept");
    let AcceptOutcome::Duplicate(duplicate) = &second else {
        panic!("same key + same payload must be a duplicate: {second:?}");
    };
    assert_eq!(
        duplicate.receipt_id, "receipt:r1",
        "the original receipt comes back"
    );
    assert_eq!(
        store
            .admission(&key)
            .expect("admission")
            .expect("row")
            .receipt_id,
        "receipt:r1"
    );

    let conflict = store
        .accept_submission(&key, &json!({"text": "something else"}), "receipt:r3", None)
        .expect("conflict is not an error");
    match conflict {
        AcceptOutcome::Conflict {
            stored_digest,
            offered_digest,
            receipt,
            ..
        } => {
            assert_eq!(stored_digest, receipt.payload_digest);
            assert_ne!(offered_digest, stored_digest);
            assert_eq!(receipt.receipt_id, "receipt:r1");
        }
        other => panic!("expected a conflict, got {other:?}"),
    }
    let row = store.admission(&key).expect("admission").expect("row");
    assert_eq!(
        row.payload_digest,
        payload_digest(&payload).expect("digest")
    );
    assert_eq!(row.receipt_id, "receipt:r1");
    assert_eq!(row.accepted_sequence, 1);
}

#[test]
fn the_same_submission_id_in_another_scope_is_a_different_submission() {
    let root = temp_root("cross-scope");
    let store = open(&root);
    let payload = json!({"text": "same words"});
    let base = dedup("session:s1", "branch:b1", "submission:shared");
    let other_branch = dedup("session:s1", "branch:b2", "submission:shared");
    let other_session = dedup("session:s2", "branch:b1", "submission:shared");

    for (index, key) in [&base, &other_branch, &other_session].iter().enumerate() {
        let outcome = store
            .accept_submission(key, &payload, &format!("receipt:r{}", index + 1), None)
            .expect("accept");
        assert!(
            matches!(outcome, AcceptOutcome::New(_)),
            "cross-scope keys must not deduplicate: {outcome:?}"
        );
    }
    // Same payload, three receipts: payload equality never deduplicates keys.
    assert_eq!(
        store
            .admission(&base)
            .expect("row")
            .expect("some")
            .accepted_sequence,
        1
    );
    assert_eq!(
        store
            .admission(&other_branch)
            .expect("row")
            .expect("some")
            .accepted_sequence,
        2
    );
    assert_eq!(
        store
            .admission(&other_session)
            .expect("row")
            .expect("some")
            .accepted_sequence,
        3
    );
}

#[test]
fn a_client_supplied_digest_is_checked_not_trusted() {
    let root = temp_root("client-digest");
    let store = open(&root);
    let key = dedup("session:s1", "branch:b1", "submission:sub1");
    let error = store
        .accept_submission(
            &key,
            &json!({"text": "real"}),
            "receipt:r1",
            Some("sha256:0000000000000000000000000000000000000000000000000000000000000000"),
        )
        .expect_err("a wrong client digest must be rejected");
    assert_eq!(error.code(), "illegal_state");
    assert!(store.admission(&key).expect("query").is_none());
}

#[test]
fn acceptance_survives_a_reopen_and_stays_accepted_without_an_event() {
    let root = temp_root("accepted-not-admitted");
    let key = dedup("session:s1", "branch:b1", "submission:sub1");
    let payload = json!({"text": "crash before the event"});
    {
        let store = open(&root);
        store
            .accept_submission(&key, &payload, "receipt:r1", None)
            .expect("accept");
        assert!(!store
            .admission(&key)
            .expect("row")
            .expect("row")
            .is_admitted());
    }
    let reopened = open(&root);
    let record = reopened.admission(&key).expect("row").expect("row");
    assert_eq!(record.status, "accepted");
    assert!(record.admitted_event_id.is_none());
    let duplicate = reopened
        .accept_submission(&key, &payload, "receipt:r9", None)
        .expect("duplicate after reopen");
    assert!(
        matches!(duplicate, AcceptOutcome::Duplicate(_)),
        "an accepted-but-not-admitted submission is replayed, not rejected: {duplicate:?}"
    );
}

#[test]
fn admitted_intent_and_receipt_event_commit_together() {
    let root = temp_root("intent-receipt-batch");
    let store = open(&root);
    let identity = identity("session:batch", "branch:main").with_turn("turn:batch");
    let key = DedupKey::from_identity(&identity, "submission:steer");
    store
        .accept_submission(&key, &json!({"text":"steer"}), "receipt:steer", None)
        .expect("accept");
    let mut intent = user_intent_event(&identity, "submission:steer", "receipt:steer", "steer");
    intent.payload["intentKind"] = json!("steering");
    let receipt = NewEvent::new(
        "event:receipt-steer",
        Category::SteeringReceipt,
        &identity,
        json!({"submissionId":"submission:steer","acceptedAt":"2026-01-01T00:00:00.000Z","status":"accepted"}),
    );
    let written = store
        .append_admitted_intent_with_events(intent, vec![receipt])
        .expect("atomic append");
    assert_eq!(written.len(), 2);
    drop(store);
    let reopened = open(&root);
    let events = reopened
        .read_all_events("session:batch", "branch:main")
        .expect("events");
    assert_eq!(
        events
            .iter()
            .map(|event| event.category)
            .collect::<Vec<_>>(),
        [Category::UserIntent, Category::SteeringReceipt]
    );
    assert!(reopened
        .admission(&key)
        .expect("admission")
        .unwrap()
        .is_admitted());
}

#[test]
fn steering_receipt_transitions_are_conditional_and_never_double_write() {
    let root = temp_root("steering-transition");
    let store = open(&root);
    let identity = identity("session:steer", "branch:main").with_turn("turn:steer");
    admitted_steering(&store, &identity, "submission:steer", "receipt:steer");

    let accepted = store
        .steering_receipt("session:steer", "branch:main", "submission:steer")
        .expect("read receipt")
        .expect("receipt exists");
    assert_eq!(accepted.status, "accepted");
    assert_eq!(accepted.target_turn_id.as_deref(), Some("turn:steer"));

    let first = store
        .append_steering_receipt(
            steering_state_event(&identity, "submission:steer", "drained", None),
            Some("accepted"),
        )
        .expect("first transition");
    assert!(matches!(first, SteeringReceiptAppend::Appended(_)));
    let events_after_first = store
        .read_all_events("session:steer", "branch:main")
        .expect("events")
        .len();

    let retry = store
        .append_steering_receipt(
            steering_state_event(&identity, "submission:steer", "drained", None),
            Some("accepted"),
        )
        .expect("a retry answers instead of failing");
    assert!(matches!(
        retry,
        SteeringReceiptAppend::Unchanged(ref record)
            if record.status == "drained" && record.event_id == "event:steer-drained"
    ));
    let other = store
        .append_steering_receipt(
            steering_state_event(&identity, "submission:steer", "deferred", None),
            Some("accepted"),
        )
        .expect("a stale predecessor answers instead of appending");
    assert!(matches!(
        other,
        SteeringReceiptAppend::Unchanged(ref record) if record.status == "drained"
    ));
    let missing = store
        .append_steering_receipt(
            steering_state_event(&identity, "submission:absent", "drained", None),
            Some("accepted"),
        )
        .expect_err("a transition with no predecessor is an error, not an append");
    assert_eq!(missing.code(), "illegal_state");
    assert_eq!(
        store
            .read_all_events("session:steer", "branch:main")
            .expect("events")
            .len(),
        events_after_first,
        "only the first transition is allowed to write"
    );
}

#[test]
fn racing_steering_transitions_converge_on_one_terminal_event() {
    let root = temp_root("steering-race");
    let store = open(&root);
    let identity = identity("session:race", "branch:main").with_turn("turn:race");
    admitted_steering(&store, &identity, "submission:race", "receipt:race");

    let drain = {
        let store = store.clone();
        let identity = identity.clone();
        std::thread::spawn(move || {
            store
                .append_steering_receipt(
                    steering_state_event(&identity, "submission:race", "drained", None),
                    Some("accepted"),
                )
                .expect("drain transition")
        })
    };
    let close = {
        let store = store.clone();
        let identity = identity.clone();
        std::thread::spawn(move || {
            store
                .append_steering_receipt(
                    steering_state_event(
                        &identity,
                        "submission:race",
                        "deferred",
                        Some("closed for the next turn"),
                    ),
                    Some("accepted"),
                )
                .expect("close transition")
        })
    };
    let drain = drain.join().expect("drain thread");
    let close = close.join().expect("close thread");
    let appended = [&drain, &close]
        .into_iter()
        .filter(|outcome| matches!(outcome, SteeringReceiptAppend::Appended(_)))
        .count();
    assert_eq!(appended, 1, "one expected predecessor may be spent once");
    let (drain, close) = match (drain, close) {
        (SteeringReceiptAppend::Appended(drain), SteeringReceiptAppend::Unchanged(close))
        | (SteeringReceiptAppend::Unchanged(close), SteeringReceiptAppend::Appended(drain)) => {
            (drain, close)
        }
        other => panic!("one side must lose the race: {other:?}"),
    };
    assert_eq!(drain.event_id, close.event_id);
    assert_eq!(drain.status, close.status);

    let states: Vec<String> = store
        .read_all_events("session:race", "branch:main")
        .expect("events")
        .into_iter()
        .filter(|event| event.category == Category::SteeringReceipt)
        .map(|event| event.payload["status"].as_str().unwrap().to_string())
        .collect();
    assert_eq!(states, ["accepted", drain.status.as_str()]);
}

#[test]
fn admission_is_idempotent_for_one_event_and_rejects_a_second() {
    let root = temp_root("admit");
    let store = open(&root);
    let key = dedup("session:s1", "branch:b1", "submission:sub1");
    store
        .accept_submission(&key, &json!({"text": "x"}), "receipt:r1", None)
        .expect("accept");
    store
        .admit_submission(&key, "event:sub1", "2026-01-01T00:00:00.000Z")
        .expect("admit");
    store
        .admit_submission(&key, "event:sub1", "2026-01-01T00:00:01.000Z")
        .expect("re-admitting the same event is a no-op");
    let error = store
        .admit_submission(&key, "event:other", "2026-01-01T00:00:02.000Z")
        .expect_err("a second event for one submission must be refused");
    assert_eq!(error.code(), "illegal_state");
    assert_eq!(
        store.admission(&key).expect("row").expect("row").status,
        "admitted"
    );
}

#[test]
fn durable_is_not_visible_until_the_publish_batch_runs() {
    let root = temp_root("watermark");
    let store = open(&root);
    let identity = identity("session:s1", "branch:b1");
    let events = store
        .append_events(vec![
            user_intent_event(&identity, "submission:s1", "receipt:r1", "first"),
            model_message_event(&identity, "request:r1", "hello"),
        ])
        .expect("append");
    assert_eq!(events.len(), 2);
    assert!(events
        .iter()
        .all(|event| event.watermark.stage == Stage::Durable));
    assert!(events
        .iter()
        .all(|event| event.watermark.published_at.is_none()));

    // The commit happened; visibility has not.
    assert_eq!(
        store.high_watermark("session:s1", "branch:b1").expect("hw"),
        0
    );
    assert_eq!(
        store
            .durable_high_watermark("session:s1", "branch:b1")
            .expect("draft hw"),
        2
    );
    assert!(
        store
            .read_events("session:s1", "branch:b1", 1, 10)
            .expect("read")
            .is_empty(),
        "a durable row must not be served before it is published"
    );

    let published = store
        .publish_through("session:s1", "branch:b1", 2)
        .expect("publish");
    assert_eq!(published.len(), 2);
    for event in &published {
        assert_eq!(event.watermark.stage, Stage::Published);
        let published_at = event
            .watermark
            .published_at
            .as_deref()
            .expect("publishedAt");
        let durable: u128 =
            pet_kernel::time::parse_rfc3339_millis(&event.watermark.durable_at).expect("durableAt");
        let published_ms =
            pet_kernel::time::parse_rfc3339_millis(published_at).expect("publishedAt");
        assert!(published_ms >= durable, "W2: durableAt <= publishedAt");
    }
    assert_eq!(
        store.high_watermark("session:s1", "branch:b1").expect("hw"),
        2
    );
    let read = store
        .read_events("session:s1", "branch:b1", 1, 10)
        .expect("read");
    assert_eq!(read.len(), 2);
    assert_eq!(read[0].sequence, 1);
    assert_eq!(read[1].sequence, 2);
}

#[test]
fn sequences_are_monotonic_per_branch_and_independent_across_branches() {
    let root = temp_root("sequences");
    let store = open(&root);
    let b1 = identity("session:s1", "branch:b1");
    let b2 = identity("session:s1", "branch:b2");
    store
        .append_events(vec![
            user_intent_event(&b1, "submission:s1", "receipt:r1", "a"),
            user_intent_event(&b2, "submission:s2", "receipt:r2", "b"),
        ])
        .expect("append");
    let more = store
        .append_events(vec![user_intent_event(
            &b1,
            "submission:s3",
            "receipt:r3",
            "c",
        )])
        .expect("append");
    assert_eq!(more[0].sequence, 2, "branch b1 continues its own counter");
    assert_eq!(
        store.high_watermark("session:s1", "branch:b2").expect("hw"),
        0,
        "nothing is published yet"
    );
    store
        .publish_through("session:s1", "branch:b2", 1)
        .expect("publish b2");
    assert_eq!(
        store
            .high_watermark("session:s1", "branch:b2")
            .expect("hw b2"),
        1
    );
    assert_eq!(
        store
            .high_watermark("session:s1", "branch:b1")
            .expect("hw b1"),
        0,
        "publishing one branch must not publish another"
    );
}

#[test]
fn a_second_writer_is_refused_with_the_holder_identity() {
    let root = temp_root("lease");
    let store = open(&root);
    let error = Store::open(StoreOptions::new(
        &root,
        "profile:test",
        "instance:other",
        2,
    ))
    .expect_err("the second writer must fail");
    assert_eq!(error.code(), "lease_held");
    match error {
        StoreError::LeaseHeld { holder, .. } => {
            let holder = holder.expect("holder content is readable");
            assert_eq!(holder.instance_id, "instance:writer");
            assert_eq!(holder.instance_epoch, 1);
            assert_eq!(holder.pid, std::process::id());
        }
        other => panic!("expected lease_held, got {other:?}"),
    }
    drop(store);
    // The lock is released with the process/handle: a new writer may now open.
    let _reopened = open(&root);
}

#[test]
fn an_unsupported_format_is_refused_and_explained_not_migrated() {
    let root = temp_root("format-gate");
    {
        let _store = open(&root);
    }
    let db = schema::db_path(&root);
    let connection = rusqlite::Connection::open(&db).expect("open raw");
    connection
        .execute(
            "UPDATE meta SET value = '99' WHERE key = 'format_version'",
            [],
        )
        .expect("bump format");
    drop(connection);

    let error = Store::open(StoreOptions::new(&root, "profile:test", "instance:w", 1))
        .expect_err("format 99 must be refused");
    assert_eq!(error.code(), "store_format_unsupported");
    let note = std::fs::read_to_string(root.join(schema::OPEN_FAILURE_FILE)).expect("failure note");
    assert!(note.contains("format_version is 99"), "{note}");
    assert!(note.contains("data preserved"), "{note}");

    // Nothing was rewritten: the recorded version is still 99.
    let connection = rusqlite::Connection::open(&db).expect("open raw again");
    let version: String = connection
        .query_row(
            "SELECT value FROM meta WHERE key='format_version'",
            [],
            |row| row.get(0),
        )
        .expect("read version");
    assert_eq!(version, "99");
}

#[test]
fn a_damaged_tail_is_truncated_with_a_bounded_audit() {
    let root = temp_root("bad-tail");
    {
        let store = open(&root);
        let identity = identity("session:s1", "branch:b1");
        store
            .append_events(vec![
                user_intent_event(&identity, "submission:s1", "receipt:r1", "one"),
                model_message_event(&identity, "request:r1", "two"),
                model_message_event(&identity, "request:r2", "three"),
            ])
            .expect("append");
        store
            .publish_through("session:s1", "branch:b1", 2)
            .expect("publish two");
    }
    let db = schema::db_path(&root);
    {
        let connection = rusqlite::Connection::open(&db).expect("raw");
        connection
            .execute(
                "UPDATE events SET envelope = replace(envelope, 'three', 'thr33') WHERE sequence = 3",
                [],
            )
            .expect("damage the unpublished tail row");
    }

    let store = open(&root);
    let report = store.recovery_report();
    let truncation = report.truncation.as_ref().expect("tail must be truncated");
    assert_eq!(truncation.dropped_rows, 1);
    assert_eq!(truncation.first_dropped_sequence, 3);
    assert!(truncation.dropped_rows <= 256);
    assert_eq!(truncation.last_sequence, 2);
    assert_eq!(
        store.high_watermark("session:s1", "branch:b1").expect("hw"),
        2,
        "published rows survive a tail truncation"
    );
    let audit = store.audit_log(10).expect("audit");
    assert!(
        audit.iter().any(|entry| entry.kind == "tail_truncated"),
        "recovery must leave an audit entry: {audit:?}"
    );
    assert!(
        !root.join(schema::OPEN_FAILURE_FILE).is_file(),
        "a tail truncation is a normal open, not a refusal"
    );
}

#[test]
fn a_published_row_in_an_interleaved_bad_suffix_prevents_truncation() {
    let root = temp_root("interleaved-bad-tail");
    {
        let store = open(&root);
        let a = identity("session:s1", "branch:b1");
        let b = identity("session:s1", "branch:b2");
        store
            .append_events(vec![
                model_message_event(&a, "request:a1", "a1"),
                model_message_event(&a, "request:a2", "a2"),
                model_message_event(&b, "request:b1", "b1"),
                model_message_event(&b, "request:b2", "b2"),
                model_message_event(&b, "request:b3", "b3"),
                model_message_event(&b, "request:b4", "b4"),
                model_message_event(&a, "request:a3", "a3"),
            ])
            .expect("append interleaved branches");
        store
            .publish_through("session:s1", "branch:b1", 3)
            .expect("publish branch a");
    }
    let mut conn = rusqlite::Connection::open(schema::db_path(&root)).expect("raw");
    assert_eq!(
        conn.execute(
            "UPDATE events SET envelope = 'broken' WHERE event_id IN ('event:msg-b4', 'event:msg-a3')",
            [],
        )
        .expect("damage unpublished b4 followed by published a3"),
        2
    );

    let error =
        pet_store::recovery::verify_and_recover(&mut conn, &root, 2, FsyncScope::ProcessKill)
            .expect_err("the published row in the bad suffix must prevent truncation");
    assert!(matches!(
        error,
        StoreError::Corrupt {
            kind: pet_store::CorruptionKind::MidLogRow,
            ..
        }
    ));
    assert_eq!(recovery_event_count(&conn), 7);
    assert_eq!(tail_truncation_audit_count(&conn), 0);
    assert!(schema::open_failure_path(&root).is_file());
}

fn recovery_event_count(conn: &rusqlite::Connection) -> i64 {
    conn.query_row("SELECT COUNT(*) FROM events", [], |row| row.get(0))
        .expect("count event rows")
}

fn tail_truncation_audit_count(conn: &rusqlite::Connection) -> i64 {
    conn.query_row(
        "SELECT COUNT(*) FROM recovery_audit WHERE kind = 'tail_truncated'",
        [],
        |row| row.get(0),
    )
    .expect("count truncation audits")
}

fn damage_unpublished_tail(root: &Path) -> rusqlite::Connection {
    {
        let store = open(root);
        let branch = identity("session:s1", "branch:b1");
        store
            .append_events(vec![
                model_message_event(&branch, "request:r1", "one"),
                model_message_event(&branch, "request:r2", "two"),
                model_message_event(&branch, "request:r3", "three"),
            ])
            .expect("append");
        store
            .publish_through("session:s1", "branch:b1", 1)
            .expect("publish first row");
    }
    let conn = rusqlite::Connection::open(schema::db_path(root)).expect("raw");
    assert_eq!(
        conn.execute(
            "UPDATE events SET envelope = 'broken' WHERE sequence > 1",
            []
        )
        .expect("damage the unpublished tail"),
        2
    );
    conn
}

#[test]
fn a_failed_truncation_audit_rolls_back_deleted_rows() {
    let root = temp_root("tail-audit-failure");
    let mut conn = damage_unpublished_tail(&root);
    conn.execute_batch(
        "CREATE TEMP TRIGGER reject_tail_audit BEFORE INSERT ON main.recovery_audit
         WHEN NEW.kind = 'tail_truncated'
         BEGIN
             SELECT RAISE(ABORT, 'injected tail audit failure');
         END;",
    )
    .expect("inject SQLite audit insert failure");

    let error =
        pet_store::recovery::verify_and_recover(&mut conn, &root, 2, FsyncScope::ProcessKill)
            .expect_err("the failed audit insert must reject recovery");
    assert!(matches!(
        error,
        StoreError::Sqlite(ref detail) if detail.contains("injected tail audit failure")
    ));
    assert_eq!(recovery_event_count(&conn), 3);
    assert_eq!(tail_truncation_audit_count(&conn), 0);
    drop(conn);

    // The TEMP trigger is gone on the new connection. Retrying commits both writes.
    let mut conn = rusqlite::Connection::open(schema::db_path(&root)).expect("raw again");
    let report =
        pet_store::recovery::verify_and_recover(&mut conn, &root, 2, FsyncScope::ProcessKill)
            .expect("retry recovery without the injected error");
    assert!(report.truncation.is_some());
    assert_eq!(recovery_event_count(&conn), 1);
    assert_eq!(tail_truncation_audit_count(&conn), 1);
}

#[test]
fn a_fully_unpublished_bad_suffix_within_the_bound_is_truncated_and_audited() {
    let root = temp_root("unpublished-bad-suffix");
    let mut conn = damage_unpublished_tail(&root);

    let report =
        pet_store::recovery::verify_and_recover(&mut conn, &root, 2, FsyncScope::ProcessKill)
            .expect("recover the unpublished tail");
    let truncation = report.truncation.expect("tail truncation report");
    assert_eq!(truncation.dropped_rows, 2);
    assert_eq!(truncation.first_dropped_sequence, 2);
    drop(conn);

    let conn = rusqlite::Connection::open(schema::db_path(&root)).expect("raw again");
    assert_eq!(recovery_event_count(&conn), 1);
    assert_eq!(tail_truncation_audit_count(&conn), 1);
}

/// One branch (the *long* one) publishes far ahead of the other, whose damaged row is
/// the last physical row. Publishing is branch-local, so that row is an unpublished
/// tail of its own branch however far the other branch got.
fn recover_damaged_short_tail(label: &str, long: &str, short: &str) {
    let root = temp_root(label);
    let session = "session:boundaries";
    {
        let store = open(&root);
        append_messages(&store, &identity(session, long), "longmsg", 1_000);
        append_messages(&store, &identity(session, short), "shortmsg", 3);
        store
            .publish_through(session, long, 1_000)
            .expect("publish the long branch");
        store
            .publish_through(session, short, 2)
            .expect("publish the short branch");
    }
    {
        let conn = rusqlite::Connection::open(schema::db_path(&root)).expect("raw");
        assert_eq!(
            conn.execute(
                "UPDATE events SET envelope = 'broken' \
                 WHERE session_id = ?1 AND branch_id = ?2 AND sequence = 3",
                rusqlite::params![session, short],
            )
            .expect("damage the short branch's unpublished tail row"),
            1
        );
    }

    let store = open(&root);
    let truncation = store
        .recovery_report()
        .truncation
        .as_ref()
        .expect("the short branch's unpublished tail is a tail, not mid-log corruption");
    assert_eq!(truncation.dropped_rows, 1);
    assert_eq!(truncation.first_dropped_sequence, 3);
    assert_eq!(truncation.last_sequence, 2);
    assert_eq!(
        store.high_watermark(session, short).expect("short hw"),
        2,
        "the short branch keeps everything it published"
    );
    assert_eq!(
        store
            .read_all_events(session, short)
            .expect("short events")
            .len(),
        2
    );
    assert_eq!(
        store.high_watermark(session, long).expect("long hw"),
        1_000,
        "the long branch keeps its published history"
    );
    assert_eq!(
        store
            .read_all_events(session, long)
            .expect("long events")
            .len(),
        1_000
    );
    assert!(
        !root.join(schema::OPEN_FAILURE_FILE).is_file(),
        "a branch-local tail truncation is a normal open, not a refusal"
    );
}

#[test]
fn a_damaged_unpublished_tail_of_a_short_branch_survives_a_long_branch_publishing_far_ahead() {
    recover_damaged_short_tail("tail-boundary-long-first", "branch:a", "branch:b");
}

#[test]
fn the_short_branch_tail_is_still_a_tail_when_the_branch_roles_are_swapped() {
    recover_damaged_short_tail("tail-boundary-short-first", "branch:b", "branch:a");
}

#[test]
fn a_damaged_published_tail_row_of_a_short_branch_is_still_refused() {
    let root = temp_root("published-short-tail");
    let session = "session:boundaries";
    {
        let store = open(&root);
        append_messages(&store, &identity(session, "branch:long"), "long", 1_000);
        append_messages(&store, &identity(session, "branch:short"), "short", 3);
        store
            .publish_through(session, "branch:long", 1_000)
            .expect("publish the long branch");
        store
            .publish_through(session, "branch:short", 3)
            .expect("publish the short branch");
    }
    {
        let conn = rusqlite::Connection::open(schema::db_path(&root)).expect("raw");
        assert_eq!(
            conn.execute(
                "UPDATE events SET envelope = 'broken' \
                 WHERE session_id = ?1 AND branch_id = 'branch:short' AND sequence = 3",
                [session],
            )
            .expect("damage the short branch's published tail row"),
            1
        );
    }

    let error = Store::open(StoreOptions::new(&root, "profile:test", "instance:w", 1))
        .expect_err("a published row of the short branch is not a truncatable tail");
    assert_eq!(error.code(), "storage_corrupt");
    assert!(matches!(
        error,
        StoreError::Corrupt {
            kind: pet_store::CorruptionKind::MidLogRow,
            ..
        }
    ));
    let conn = rusqlite::Connection::open(schema::db_path(&root)).expect("raw again");
    assert_eq!(
        conn.query_row(
            "SELECT COUNT(*) FROM events WHERE branch_id = 'branch:short'",
            [],
            |row| row.get::<_, i64>(0),
        )
        .expect("short row count"),
        3,
        "no row of the refused branch is dropped"
    );
    assert_eq!(
        conn.query_row(
            "SELECT COUNT(*) FROM events WHERE branch_id = 'branch:long'",
            [],
            |row| row.get::<_, i64>(0),
        )
        .expect("long row count"),
        1_000
    );
}

#[test]
fn an_unpublished_bad_row_in_front_of_later_good_rows_is_mid_log_not_a_tail() {
    // The same branch-local boundary must not turn a mid-log row into a tail: the row
    // is unpublished and beyond its branch's boundary, but good rows follow it
    // physically, so the physical tail test still refuses the open.
    let root = temp_root("mid-log-short-row");
    let session = "session:boundaries";
    {
        let store = open(&root);
        append_messages(&store, &identity(session, "branch:short"), "short", 3);
        store
            .publish_through(session, "branch:short", 2)
            .expect("publish the short branch");
        append_messages(&store, &identity(session, "branch:long"), "long", 1_000);
        store
            .publish_through(session, "branch:long", 1_000)
            .expect("publish the long branch");
    }
    {
        let conn = rusqlite::Connection::open(schema::db_path(&root)).expect("raw");
        assert_eq!(
            conn.execute(
                "UPDATE events SET envelope = 'broken' \
                 WHERE session_id = ?1 AND branch_id = 'branch:short' AND sequence = 3",
                [session],
            )
            .expect("damage a row that is followed by good rows"),
            1
        );
    }

    let error = Store::open(StoreOptions::new(&root, "profile:test", "instance:w", 1))
        .expect_err("a bad row that is not the physical tail is mid-log corruption");
    assert_eq!(error.code(), "storage_corrupt");
    let conn = rusqlite::Connection::open(schema::db_path(&root)).expect("raw again");
    assert_eq!(
        conn.query_row("SELECT COUNT(*) FROM events", [], |row| {
            row.get::<_, i64>(0)
        })
        .expect("row count"),
        1_003,
        "nothing is deleted by a refused open"
    );
    assert_eq!(tail_truncation_audit_count(&conn), 0);
}

#[test]
fn a_sequence_gap_beyond_a_short_branchs_published_boundary_is_audited_not_refused() {
    let root = temp_root("gap-branch-boundary");
    let session = "session:boundaries";
    {
        let store = open(&root);
        append_messages(&store, &identity(session, "branch:long"), "long", 1_000);
        append_messages(&store, &identity(session, "branch:short"), "short", 4);
        store
            .publish_through(session, "branch:long", 1_000)
            .expect("publish the long branch");
        store
            .publish_through(session, "branch:short", 2)
            .expect("publish the short branch");
    }
    {
        let conn = rusqlite::Connection::open(schema::db_path(&root)).expect("raw");
        assert_eq!(
            conn.execute(
                "DELETE FROM events \
                 WHERE session_id = ?1 AND branch_id = 'branch:short' AND sequence = 3",
                [session],
            )
            .expect("remove a never-published row"),
            1
        );
    }

    let store = open(&root);
    let gaps = &store.recovery_report().gaps;
    assert_eq!(gaps.len(), 1, "one hole, one report: {gaps:?}");
    assert_eq!(gaps[0].session_id, session);
    assert_eq!(gaps[0].branch_id, "branch:short");
    assert_eq!(gaps[0].missing_after_sequence, 2);
    assert!(
        gaps[0].beyond_published_boundary,
        "the hole starts above the short branch's own published boundary, not the store's"
    );
    assert!(
        store
            .audit_log(10)
            .expect("audit")
            .iter()
            .any(|entry| entry.kind == "sequence_gap_beyond_published"),
        "the gap is recorded, not silently hidden"
    );
    assert_eq!(
        store
            .high_watermark(session, "branch:short")
            .expect("short hw"),
        2
    );
}

#[test]
fn an_oversized_damaged_tail_is_refused_instead_of_truncated() {
    let root = temp_root("tail-bound");
    let session = "session:boundaries";
    let tail_rows = 260u64;
    {
        let store = open(&root);
        append_messages(&store, &identity(session, "branch:long"), "long", 1_000);
        append_messages(&store, &identity(session, "branch:short"), "short", 300);
        store
            .publish_through(session, "branch:long", 1_000)
            .expect("publish the long branch");
        store
            .publish_through(session, "branch:short", 300 - tail_rows)
            .expect("publish the short branch");
    }
    {
        let conn = rusqlite::Connection::open(schema::db_path(&root)).expect("raw");
        assert_eq!(
            conn.execute(
                "UPDATE events SET envelope = 'broken' \
                 WHERE session_id = ?1 AND branch_id = 'branch:short' AND sequence > ?2",
                rusqlite::params![session, (300 - tail_rows) as i64],
            )
            .expect("damage the whole unpublished tail"),
            tail_rows as usize
        );
    }

    let error = Store::open(StoreOptions::new(&root, "profile:test", "instance:w", 1))
        .expect_err("a tail above the row bound is not truncated");
    assert_eq!(error.code(), "storage_corrupt");
    let note = std::fs::read_to_string(root.join(schema::OPEN_FAILURE_FILE)).expect("failure note");
    assert!(note.contains("256-row tail bound"), "{note}");
    let conn = rusqlite::Connection::open(schema::db_path(&root)).expect("raw again");
    assert_eq!(recovery_event_count(&conn), 1_300, "no row is dropped");
}

#[test]
fn a_sequence_gap_inside_a_short_branchs_published_region_is_refused() {
    let root = temp_root("gap-inside-published");
    let session = "session:boundaries";
    {
        let store = open(&root);
        append_messages(&store, &identity(session, "branch:long"), "long", 1_000);
        append_messages(&store, &identity(session, "branch:short"), "short", 3);
        store
            .publish_through(session, "branch:long", 1_000)
            .expect("publish the long branch");
        store
            .publish_through(session, "branch:short", 3)
            .expect("publish the short branch");
    }
    {
        let conn = rusqlite::Connection::open(schema::db_path(&root)).expect("raw");
        assert_eq!(
            conn.execute(
                "DELETE FROM events \
                 WHERE session_id = ?1 AND branch_id = 'branch:short' AND sequence = 2",
                [session],
            )
            .expect("remove a published row"),
            1
        );
    }

    let error = Store::open(StoreOptions::new(&root, "profile:test", "instance:w", 1))
        .expect_err("a hole inside the published region is mid-log corruption");
    assert_eq!(error.code(), "storage_corrupt");
    let note = std::fs::read_to_string(root.join(schema::OPEN_FAILURE_FILE)).expect("failure note");
    assert!(note.contains("sequence gap"), "{note}");
}

#[test]
fn damage_inside_the_published_region_refuses_the_open_and_exports_read_only() {
    let root = temp_root("mid-log");
    {
        let store = open(&root);
        let identity = identity("session:s1", "branch:b1");
        store
            .append_events(vec![
                user_intent_event(&identity, "submission:s1", "receipt:r1", "one"),
                model_message_event(&identity, "request:r1", "two"),
                model_message_event(&identity, "request:r2", "three"),
            ])
            .expect("append");
        store
            .publish_through("session:s1", "branch:b1", 3)
            .expect("publish");
    }
    let db = schema::db_path(&root);
    {
        let connection = rusqlite::Connection::open(&db).expect("raw");
        connection
            .execute(
                "UPDATE events SET envelope = replace(envelope, 'two', 'TWO') WHERE sequence = 2",
                [],
            )
            .expect("damage a published row");
    }

    let error = Store::open(StoreOptions::new(&root, "profile:test", "instance:w", 1))
        .expect_err("mid-log corruption must refuse the open");
    assert_eq!(error.code(), "storage_corrupt");
    let note = std::fs::read_to_string(root.join(schema::OPEN_FAILURE_FILE)).expect("failure note");
    assert!(note.contains("mid-log corruption"), "{note}");

    let export = pet_store::export_read_only(&root, 100).expect("read-only export");
    assert_eq!(export.records.len(), 2, "the intact rows are exportable");
    assert_eq!(export.corrupt_rows, vec!["sequence:2".to_string()]);
    assert_eq!(export.corrupt_range.as_deref(), Some("sequence:2.."));

    // And nothing was repaired behind the scenes.
    let connection = rusqlite::Connection::open(&db).expect("raw again");
    let damaged: String = connection
        .query_row(
            "SELECT envelope FROM events WHERE sequence = 2",
            [],
            |row| row.get(0),
        )
        .expect("read damaged row");
    assert!(damaged.contains("TWO"), "the damaged bytes are preserved");
    let count: i64 = connection
        .query_row("SELECT COUNT(*) FROM events", [], |row| row.get(0))
        .expect("count");
    assert_eq!(count, 3, "no row was skipped or deleted");
}

#[test]
fn a_published_row_that_fails_its_checksum_is_mid_log_not_a_tail() {
    let root = temp_root("row-digest");
    let store = open(&root);
    let identity = identity("session:s1", "branch:b1");
    store
        .append_events(vec![user_intent_event(
            &identity,
            "submission:s1",
            "receipt:r1",
            "text",
        )])
        .expect("append");
    store
        .publish_through("session:s1", "branch:b1", 1)
        .expect("publish");
    drop(store);

    let db = schema::db_path(&root);
    {
        let connection = rusqlite::Connection::open(&db).expect("raw");
        connection
            .execute(
                "UPDATE events SET row_digest = ?1 WHERE sequence = 1",
                ["sha256:0000000000000000000000000000000000000000000000000000000000000000"],
            )
            .expect("damage the checksum");
    }
    let error = Store::open(StoreOptions::new(&root, "profile:test", "instance:w", 1))
        .expect_err("a published row with a broken checksum cannot be called a tail");
    assert_eq!(error.code(), "storage_corrupt");
    assert!(matches!(
        error,
        StoreError::Corrupt {
            kind: pet_store::CorruptionKind::MidLogRow,
            ..
        }
    ));
}

#[test]
fn a_row_damaged_while_open_is_reported_on_the_read_path() {
    let root = temp_root("read-integrity");
    let store = open(&root);
    let identity = identity("session:s1", "branch:b1");
    store
        .append_events(vec![user_intent_event(
            &identity,
            "submission:s1",
            "receipt:r1",
            "trusted text",
        )])
        .expect("append");
    store
        .publish_through("session:s1", "branch:b1", 1)
        .expect("publish");

    // A second connection rewrites the stored bytes behind the live store: the
    // read path must notice, because it never trusts a row without its checksum.
    {
        let connection = rusqlite::Connection::open(schema::db_path(&root)).expect("raw");
        connection
            .busy_timeout(std::time::Duration::from_secs(5))
            .expect("busy timeout");
        connection
            .execute(
                "UPDATE events SET envelope = replace(envelope, 'receipt:r1', 'receipt:rX')                  WHERE sequence = 1",
                [],
            )
            .expect("damage while open");
    }
    let error = store
        .read_events("session:s1", "branch:b1", 1, 10)
        .expect_err("the read path must not serve a row that fails its checksum");
    assert_eq!(error.code(), "storage_corrupt");
}

#[test]
fn blobs_are_referenced_after_they_land_and_verified_when_read() {
    let root = temp_root("blob-ref");
    let store = open(&root);
    let identity = identity("session:s1", "branch:b1");
    let reference: BlobRef = store.put_blob(b"full tool output").expect("put blob");
    store
        .append_events(vec![NewEvent::new(
            "event:blob-1",
            Category::UserIntent,
            &identity,
            json!({
                "submissionId": "submission:s1",
                "acceptanceReceiptRef": "receipt:r1",
                "intentKind": "user_message",
                "sourceKind": "cli",
                "payloadDigest": payload_digest(&json!({"text": "x"})).expect("digest"),
                "canonicalizationVersion": "g1-cjson-v1",
                "contentRef": reference,
            }),
        )])
        .expect("append");
    store
        .publish_through("session:s1", "branch:b1", 1)
        .expect("publish");
    let events: Vec<EventEnvelope> = store
        .read_events("session:s1", "branch:b1", 1, 10)
        .expect("read");
    let content_ref = &events[0].payload["contentRef"];
    assert_eq!(content_ref["durability"], "fsynced");
    assert_eq!(content_ref["reachable"], true);
    let digest = content_ref["digest"].as_str().expect("digest");
    assert_eq!(
        store.get_blob(digest).expect("read blob"),
        b"full tool output"
    );
}

#[test]
fn accepting_into_a_store_that_cannot_write_reports_a_storage_code() {
    // A read-only directory is not portable to fabricate on Windows, so this
    // test pins the mapping instead of pretending to run out of disk.
    let error = pet_store::classify_sqlite(&rusqlite::Error::SqliteFailure(
        rusqlite::ffi::Error::new(13),
        Some("database or disk is full".to_string()),
    ));
    assert_eq!(error.code(), "storage_full");
    let error = pet_store::classify_sqlite(&rusqlite::Error::SqliteFailure(
        rusqlite::ffi::Error::new(10),
        Some("disk I/O error".to_string()),
    ));
    assert_eq!(error.code(), "storage_io_error");
    assert!(error.is_io_failure());
}

#[test]
fn receipt_identity_is_bound_to_the_full_dedup_scope() {
    // The dedup key is (profile, backend, session, branch, submissionId). A
    // receipt id derived from the submission id alone collides as soon as the
    // same submission id is used in a second scope, which the store must never
    // turn into a storage error: those are three independent acceptances.
    let root = temp_root("receipt-scope");
    let store = open(&root);
    let payload = json!({"text": "same words, three scopes"});
    let keys = [
        dedup("session:s1", "branch:b1", "submission:shared"),
        dedup("session:s2", "branch:b1", "submission:shared"),
        dedup("session:s1", "branch:b2", "submission:shared"),
    ];
    let mut receipt_ids = Vec::new();
    let mut sequences = Vec::new();
    for key in &keys {
        let receipt_id = pet_store::derive_receipt_id(key);
        match store
            .accept_submission(key, &payload, &receipt_id, None)
            .expect("each scope must be accepted independently")
        {
            AcceptOutcome::New(receipt) => {
                assert_eq!(receipt.receipt_id, receipt_id);
                receipt_ids.push(receipt.receipt_id.clone());
                sequences.push(receipt.accepted_sequence);
            }
            other => panic!("expected a new acceptance, got {other:?}"),
        }
    }
    receipt_ids.sort();
    receipt_ids.dedup();
    assert_eq!(receipt_ids.len(), 3, "each scope needs its own receipt id");
    sequences.sort_unstable();
    assert_eq!(
        sequences,
        vec![1, 2, 3],
        "acceptedSequence stays store-scoped"
    );

    // Same scope, same key, same payload: still the original receipt.
    let duplicate = store
        .accept_submission(
            &keys[0],
            &payload,
            &pet_store::derive_receipt_id(&keys[0]),
            None,
        )
        .expect("resend");
    assert!(
        matches!(duplicate, AcceptOutcome::Duplicate(_)),
        "a resend inside one scope must be idempotent: {duplicate:?}"
    );
    // Same scope, same key, different payload: still a conflict.
    let conflict = store
        .accept_submission(
            &keys[0],
            &json!({"text": "different"}),
            &pet_store::derive_receipt_id(&keys[0]),
            None,
        )
        .expect("conflict is an outcome");
    assert!(
        matches!(conflict, AcceptOutcome::Conflict { .. }),
        "same key with other content must conflict: {conflict:?}"
    );
}

#[test]
fn a_receipt_id_reused_for_another_key_fails_with_a_readable_error() {
    let root = temp_root("receipt-collision");
    let store = open(&root);
    let first = dedup("session:s1", "branch:b1", "submission:one");
    let second = dedup("session:s2", "branch:b1", "submission:two");
    store
        .accept_submission(&first, &json!({"text": "a"}), "receipt:shared-id", None)
        .expect("first accept");
    let error = store
        .accept_submission(&second, &json!({"text": "b"}), "receipt:shared-id", None)
        .expect_err("a receipt id belongs to exactly one dedup key");
    assert_eq!(error.code(), "illegal_state");
    let text = error.to_string();
    assert!(
        text.contains("receipt:shared-id"),
        "the error must name the receipt id, got {text}"
    );
    assert!(
        !text.contains("UNIQUE constraint failed"),
        "a raw storage constraint must not be the client's error, got {text}"
    );
}

#[test]
fn the_instance_epoch_is_persisted_and_strictly_increases_across_opens() {
    let root = temp_root("epoch");
    let first = {
        let store = Store::open(StoreOptions::new(
            &root,
            "profile:test",
            "instance:first",
            5,
        ))
        .expect("first open");
        store.instance_epoch()
    };
    assert!(first >= 5, "the requested epoch is a floor, got {first}");
    drop(
        Store::open(StoreOptions::new(&root, "profile:test", "instance:w", 5))
            .expect("second open"),
    );
    let second = Store::open(StoreOptions::new(
        &root,
        "profile:test",
        "instance:third",
        1,
    ))
    .expect("third open")
    .instance_epoch();
    assert!(
        second > first,
        "a restart must move the epoch forward: {first} -> {second}"
    );
}

#[test]
fn an_import_batch_is_all_or_nothing() {
    // A failure inside the batch (here: two events claiming the same event id) must
    // roll the whole transaction back: no events, no ledger row, no sequence.
    let root = temp_root("import-atomic");
    let store = open(&root);
    let identity = identity("session:s1", "branch:b1");
    let payload = json!({
        "submissionId": "submission:legacy-1",
        "acceptanceReceiptRef": "receipt:legacy-1",
        "intentKind": "user_message",
        "sourceKind": "ui",
        "payloadDigest": payload_digest(&json!({"text": "legacy"})).expect("digest"),
        "canonicalizationVersion": "g1-cjson-v1",
    });
    let event = |id: &str| pet_store::ImportEventSpec {
        event_id: id.to_string(),
        category: pet_kernel::Category::UserIntent,
        identity: identity.clone(),
        payload: payload.clone(),
        recorded_at: "2026-01-01T00:00:00.000Z".to_string(),
    };
    let batch = pet_store::ImportBatch {
        bundle_id: "sha256:".to_string() + &"a".repeat(64),
        manifest_digest: "sha256:".to_string() + &"b".repeat(64),
        tree_digest: "sha256:".to_string() + &"c".repeat(64),
        mapping_version: "test-v1".to_string(),
        format_version: 1,
        source_name: Some("assistant".to_string()),
        generated_at: None,
        records: vec![
            pet_store::ImportRecordSpec {
                record_id: "legacy-message:one".to_string(),
                kind: "message".to_string(),
                disposition: pet_store::ImportDisposition::Imported,
                reason: None,
                wire_count: 1,
                source_file: Some("a.json".to_string()),
                source_digest: None,
                events: vec![(0, event("event:import-dup"))],
            },
            pet_store::ImportRecordSpec {
                record_id: "legacy-message:two".to_string(),
                kind: "message".to_string(),
                disposition: pet_store::ImportDisposition::Imported,
                reason: None,
                wire_count: 1,
                source_file: Some("a.json".to_string()),
                source_digest: None,
                events: vec![(0, event("event:import-dup"))],
            },
        ],
    };
    let error = store.import_bundle(batch).expect_err("the batch must fail");
    assert!(
        error.to_string().to_lowercase().contains("unique")
            || error.code() == "storage_io_error"
            || error.code() == "import_conflict",
        "unexpected error: {error}"
    );
    assert!(
        store
            .read_all_events("session:s1", "branch:b1")
            .expect("events")
            .is_empty(),
        "a failed import must leave no event behind"
    );
    assert!(store
        .imported_bundle(&("sha256:".to_string() + &"a".repeat(64)))
        .expect("bundle row")
        .is_none());
    assert_eq!(
        store
            .durable_high_watermark("session:s1", "branch:b1")
            .expect("hw"),
        0,
        "no sequence may be consumed by a failed import"
    );
}

// -- history discovery over the real store ---------------------------------

fn terminal_event(identity: &Identity, turn_id: &str) -> NewEvent {
    NewEvent::new(
        format!(
            "event:terminal-{}",
            turn_id.rsplit(':').next().unwrap_or("t")
        ),
        Category::TurnTerminal,
        identity,
        json!({
            "turnId": turn_id,
            "terminalState": "failed",
            "reasonCodes": [{"code": "provider_error", "detail": "scripted provider fault"}],
            "finalizationAttempts": 0,
        }),
    )
}

#[test]
fn a_listing_enumerates_branches_pages_by_keyset_and_reports_terminals() {
    let root = temp_root("listing");
    let store = open(&root);
    let backend = "backend:local-harness";

    let main = identity("session:s1", "branch:main").with_turn("turn:t1");
    let side = identity("session:s1", "branch:side");
    let second = identity("session:s2", "branch:main");

    store
        .append_events(vec![
            user_intent_event(&main, "submission:s1-main", "receipt:r1", "first"),
            terminal_event(&main, "turn:t1"),
            user_intent_event(&side, "submission:s1-side", "receipt:r2", "side"),
            user_intent_event(&second, "submission:s2-main", "receipt:r3", "third"),
        ])
        .expect("append");
    // The side branch stays durable-only, so its published watermark is zero and
    // its terminal is absent: "not visible yet" must not look like "finished".
    store
        .publish_through("session:s1", "branch:main", 2)
        .expect("publish main");
    store
        .publish_through("session:s2", "branch:main", 1)
        .expect("publish second");

    let first_page = store
        .list_sessions("profile:test", backend, None, 2)
        .expect("page one");
    assert_eq!(first_page.len(), 2, "the page honours its limit");
    assert_eq!(
        (
            first_page[0].session_id.as_str(),
            first_page[0].branch_id.as_str()
        ),
        ("session:s1", "branch:main")
    );
    assert_eq!(
        (
            first_page[1].session_id.as_str(),
            first_page[1].branch_id.as_str()
        ),
        ("session:s1", "branch:side"),
        "ordering is (sessionId, branchId)"
    );
    assert_eq!(first_page[0].last_sequence, 2);
    assert_eq!(first_page[0].last_published_sequence, 2);
    assert_eq!(first_page[0].event_count, 2);
    let terminal = first_page[0].terminal.as_ref().expect("published terminal");
    assert_eq!(terminal.turn_id, "turn:t1");
    assert_eq!(terminal.terminal_state, "failed");
    assert!(!terminal.recorded_at.is_empty());
    assert!(first_page[1].terminal.is_none());
    assert_eq!(first_page[1].last_sequence, 1);
    assert_eq!(
        first_page[1].last_published_sequence, 0,
        "a durable-only branch reports no published watermark"
    );

    let second_page = store
        .list_sessions(
            "profile:test",
            backend,
            Some(("session:s1", "branch:side")),
            2,
        )
        .expect("page two");
    assert_eq!(second_page.len(), 1, "no entry is repeated or skipped");
    assert_eq!(second_page[0].session_id, "session:s2");
    assert!(second_page[0].terminal.is_none());

    // A cursor at the last entry yields nothing, which is what makes the last
    // page terminating rather than endlessly re-readable.
    assert!(store
        .list_sessions(
            "profile:test",
            backend,
            Some(("session:s2", "branch:main")),
            2
        )
        .expect("exhausted page")
        .is_empty());

    // The scope is part of the query: another backend sees nothing, and another
    // profile is refused outright instead of being answered with an empty list.
    assert!(store
        .list_sessions("profile:test", "backend:other", None, 10)
        .expect("other backend")
        .is_empty());
    let error = store
        .list_sessions("profile:other", backend, None, 10)
        .expect_err("a foreign profile must be refused");
    assert_eq!(error.code(), "illegal_state");
}

#[test]
fn a_listing_uses_the_start_event_attribution_not_a_session_name_prefix() {
    let root = temp_root("listing-side-marker");
    let store = open(&root);
    let backend = "backend:local-harness";
    let ordinary = identity("session:side-user-owned", "branch:main").with_turn("turn:ordinary");
    let internal = identity("session:any-internal-id", "branch:any-branch");
    store
        .append_events(vec![
            user_intent_event(
                &ordinary,
                "submission:ordinary",
                "receipt:ordinary",
                "a user-owned session whose name begins with side",
            ),
            NewEvent::new(
                "event:side-started",
                Category::SideQuestionStarted,
                &ordinary,
                json!({
                    "sideQuestionId": "side:continuous",
                    "sideConversationId": "side:continuous",
                    "sideSessionId": internal.session_id,
                    "sideBranchId": internal.branch_id,
                    "questionPreview": "read only",
                    "status": "started",
                    "cache": {"usedSnapshot": false},
                    "durationMs": 0,
                }),
            ),
        ])
        .expect("append ordinary history and the side conversation attribution");

    let rows = store
        .list_sessions("profile:test", backend, None, 10)
        .expect("user-facing history listing");
    assert_eq!(rows.len(), 1, "{rows:?}");
    assert_eq!(rows[0].session_id, "session:side-user-owned");
    assert_eq!(rows[0].branch_id, "branch:main");

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_listing_keeps_side_sessions_hidden_after_retention_removes_the_start_event() {
    let root = temp_root("listing-side-retention");
    let mut options = StoreOptions::new(&root, "profile:test", "instance:writer", 1);
    options.retention = Some(RetentionPolicy::from_limits(1, 365 * 86_400));
    let store = Store::open(options).expect("store with retention");
    let backend = "backend:local-harness";
    let ordinary = identity("session:side-user-owned", "branch:main").with_turn("turn:ordinary");
    let internal = identity("session:any-internal-id", "branch:any-branch").with_turn("turn:side");
    let mut events = vec![
        user_intent_event(
            &ordinary,
            "submission:ordinary",
            "receipt:ordinary",
            "ordinary",
        ),
        NewEvent::new(
            "event:side-started",
            Category::SideQuestionStarted,
            &ordinary,
            json!({
                "sideQuestionId": "side:continuous",
                "sideConversationId": "side:continuous",
                "sideSessionId": internal.session_id,
                "sideBranchId": internal.branch_id,
                "questionPreview": "read only",
                "status": "started",
                "cache": {"usedSnapshot": false},
                "durationMs": 0,
            }),
        ),
        user_intent_event(
            &internal,
            "submission:side-sample-1",
            "receipt:side-sample-1",
            "read only",
        ),
    ];
    for index in 0..2 {
        events.push(user_intent_event(
            &ordinary,
            &format!("submission:later-{index}"),
            &format!("receipt:later-{index}"),
            "later main history",
        ));
    }
    store.append_events(events).expect("append histories");
    store
        .accept_submission(
            &DedupKey::from_identity(&internal, "submission:side-sample-1"),
            &json!({"text": "read only"}),
            "receipt:side-sample-1",
            None,
        )
        .expect("durable side acceptance");
    store
        .publish_through(&ordinary.session_id, &ordinary.branch_id, 4)
        .expect("publish main history");
    store
        .publish_through(&internal.session_id, &internal.branch_id, 1)
        .expect("publish side history");
    store.prune().expect("prune the parent start event");
    assert!(store
        .read_all_events(&ordinary.session_id, &ordinary.branch_id)
        .unwrap()
        .iter()
        .all(|event| event.category != Category::SideQuestionStarted));

    let rows = store
        .list_sessions("profile:test", backend, None, 10)
        .expect("listing after retention");
    assert_eq!(rows.len(), 1, "{rows:?}");
    assert_eq!(rows[0].session_id, "session:side-user-owned");

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_listing_without_a_limit_is_refused() {
    let root = temp_root("listing-zero");
    let store = open(&root);
    let error = store
        .list_sessions("profile:test", "backend:local-harness", None, 0)
        .expect_err("limit=0 cannot make progress");
    assert_eq!(error.code(), "illegal_state");

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_blob_read_is_gated_on_a_reference_that_the_log_actually_carries() {
    let root = temp_root("blob-gate");
    let store = open(&root);
    let identity = identity("session:s1", "branch:b1");
    let reference: BlobRef = store.put_blob(b"the whole tool output").expect("put blob");
    let digest = reference.digest.clone();
    store
        .append_events(vec![NewEvent::new(
            "event:blob-gate",
            Category::UserIntent,
            &identity,
            json!({
                "submissionId": "submission:s1",
                "acceptanceReceiptRef": "receipt:r1",
                "intentKind": "user_message",
                "sourceKind": "cli",
                "payloadDigest": payload_digest(&json!({"text": "x"})).expect("digest"),
                "canonicalizationVersion": "g1-cjson-v1",
                "contentRef": reference,
            }),
        )])
        .expect("append");
    store
        .publish_through("session:s1", "branch:b1", 1)
        .expect("publish");

    assert!(store
        .blob_is_referenced("profile:test", &digest)
        .expect("referenced"));
    // Landing bytes is not a reference: the gate follows the log, not the disk.
    let unreferenced = store
        .put_blob(b"landed but never referenced")
        .expect("put blob")
        .digest;
    assert!(!store
        .blob_is_referenced("profile:test", &unreferenced)
        .expect("unreferenced"));
    assert!(store.blob_is_referenced("profile:other", &digest).is_err());
    assert!(store
        .blob_is_referenced("profile:test", "not-a-digest")
        .is_err());

    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn pending_steering_commits_its_text_ref_target_and_generation_once() {
    let root = temp_root("pending-steering");
    let store = open(&root);
    let identity = identity("session:steer", "branch:main").with_turn("turn:steer");
    let payload = json!({"text": "keep this correction"});
    let key = DedupKey::from_identity(&identity, "submission:pending-1");
    let receipt = match store
        .accept_submission(&key, &payload, "receipt:pending-1", None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("unexpected conflict"),
    };
    let content = store
        .put_blob(b"keep this correction")
        .expect("content blob");
    let save = |submission: &str, text: &[u8]| PendingSteeringSave {
        dedup: DedupKey::from_identity(&identity, submission),
        target_turn_id: "turn:steer".to_string(),
        receipt_id: format!("receipt:{}", submission.replace(':', "-")),
        accepted_at: receipt.accepted_at.clone(),
        payload_digest: receipt.payload_digest.clone(),
        content_ref: store.put_blob(text).expect("blob"),
        source_kind: "ui".to_string(),
        machine_subtype: None,
    };
    let first = store
        .save_pending_steering(PendingSteeringSave {
            dedup: key.clone(),
            receipt_id: receipt.receipt_id.clone(),
            content_ref: content.clone(),
            ..save("submission:pending-1", b"keep this correction")
        })
        .expect("save pending");
    assert_eq!(first.generation, 1);
    assert_eq!(first.target_turn_id, "turn:steer");
    assert_eq!(first.content_ref.digest, content.digest);
    assert_eq!(first.state, pet_store::PENDING_STEERING_PENDING);

    let retry = store
        .save_pending_steering(PendingSteeringSave {
            dedup: key.clone(),
            receipt_id: receipt.receipt_id.clone(),
            content_ref: content.clone(),
            ..save("submission:pending-1", b"keep this correction")
        })
        .expect("idempotent retry");
    assert_eq!(
        retry, first,
        "a duplicate submission answers the original row without advancing the generation"
    );

    let second = store
        .save_pending_steering(save("submission:pending-2", b"second correction"))
        .expect("second pending");
    assert_eq!(
        second.generation, 2,
        "a second real steering advances the target turn's user generation"
    );

    store
        .resolve_pending_steering(&key, pet_store::PENDING_STEERING_DEFERRED, None)
        .expect("resolve first");
    let after = store
        .pending_steering_for_turn("session:steer", "branch:main", "turn:steer")
        .expect("pending for turn");
    assert_eq!(
        after
            .iter()
            .map(|row| row.submission_id.as_str())
            .collect::<Vec<_>>(),
        vec!["submission:pending-2"]
    );
    drop(store);

    let reopened = open(&root);
    let stored = reopened
        .pending_steering(&key)
        .expect("read pending")
        .expect("row survives reopen");
    assert_eq!(stored.state, pet_store::PENDING_STEERING_DEFERRED);
    assert_eq!(stored.content_ref.digest, content.digest);
    assert_eq!(stored.generation, 1);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_machine_pending_steering_does_not_advance_the_user_generation() {
    let root = temp_root("pending-steering-machine");
    let store = open(&root);
    let identity = identity("session:steer", "branch:main").with_turn("turn:steer");
    let content = store.put_blob(b"machine guidance").expect("blob");
    let save = |submission: &str, source_kind: &str, subtype: Option<&str>| PendingSteeringSave {
        dedup: DedupKey::from_identity(&identity, submission),
        target_turn_id: "turn:steer".to_string(),
        receipt_id: format!("receipt:{}", submission.replace(':', "-")),
        accepted_at: "2026-01-01T00:00:00.000Z".to_string(),
        payload_digest: "sha256:0000000000000000000000000000000000000000000000000000000000000000"
            .to_string(),
        content_ref: content.clone(),
        source_kind: source_kind.to_string(),
        machine_subtype: subtype.map(str::to_string),
    };
    let user = store
        .save_pending_steering(save("submission:user-1", "ui", None))
        .expect("user pending");
    assert_eq!(user.generation, 1);
    let machine = store
        .save_pending_steering(save(
            "submission:machine-1",
            "integration",
            Some("checkpoint"),
        ))
        .expect("machine pending");
    assert_eq!(
        machine.generation, 1,
        "machine guidance does not advance the target turn's user generation"
    );
    let second_user = store
        .save_pending_steering(save("submission:user-2", "ui", None))
        .expect("second user pending");
    assert_eq!(second_user.generation, 2);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn the_recent_read_returns_the_newest_events_not_the_oldest() {
    // Context assembly reads a bounded window of history. Reading from sequence 1
    // with a limit returned the *oldest* events, so on a long session the newest
    // user message never reached the model and the turn answered something the
    // user had already moved past.
    let root = temp_root("recent");
    let store = open(&root);
    let identity = identity("session:s1", "branch:b1");
    let mut batch = Vec::new();
    for index in 0..5u64 {
        batch.push(NewEvent::new(
            format!("event:e{index}"),
            Category::UserIntent,
            &identity,
            json!({
                "submissionId": format!("submission:s{index}"),
                "acceptanceReceiptRef": "receipt:r",
                "intentKind": "user_message",
                "sourceKind": "cli",
                "payloadDigest": payload_digest(&json!({"text": index.to_string()})).expect("digest"),
                "canonicalizationVersion": "g1-cjson-v1",
            }),
        ));
    }
    store.append_events(batch).expect("append");
    store
        .publish_through("session:s1", "branch:b1", 5)
        .expect("publish");

    let recent = store
        .read_recent_events("session:s1", "branch:b1", 2)
        .expect("recent read");
    assert_eq!(
        recent
            .iter()
            .map(|event| event.sequence)
            .collect::<Vec<_>>(),
        vec![4, 5],
        "the tail, still in sequence order"
    );
    // The floor read is unchanged: it is a resume cursor, not a window.
    let from_floor = store
        .read_events("session:s1", "branch:b1", 1, 2)
        .expect("floor read");
    assert_eq!(
        from_floor
            .iter()
            .map(|event| event.sequence)
            .collect::<Vec<_>>(),
        vec![1, 2]
    );
    // Asking for more than exists returns everything, not an error.
    let all = store
        .read_recent_events("session:s1", "branch:b1", 100)
        .expect("recent read");
    assert_eq!(all.len(), 5);

    let _ = std::fs::remove_dir_all(&root);
}

// -- branch publication gates ------------------------------------------------

/// A branch's publication gate exists while a writer holds it, and no longer.
///
/// The gate is what keeps one writer's `append + publish` pair from being split by another
/// writer's publish, and a long-running deployment visits branch after branch. A gate kept after
/// its last writer pins one mutex per branch ever touched; two gates created for the same branch
/// at the same time stop being a gate at all. Both are pinned here, because the cheap way to fix
/// the first is to break the second.
#[test]
fn a_branch_publication_gate_lives_only_while_it_is_held() {
    let root = temp_root("publish-gates");
    let store = open(&root);
    for index in 0..128u64 {
        store
            .publish_through("session:gates", &format!("branch:visit-{index}"), 0)
            .expect("publish");
    }
    assert!(
        store.branch_publish_gate_count() <= 1,
        "128 branches were visited, so only the one just used may still hold a gate: {}",
        store.branch_publish_gate_count()
    );

    // Contention: eight writers, one branch, one gate. A second writer inside the window means
    // two gates existed for the same branch, which is the split the gate exists to prevent.
    let inside = Arc::new(AtomicUsize::new(0));
    let overlaps = Arc::new(AtomicUsize::new(0));
    let mut writers = Vec::new();
    for _ in 0..8 {
        let store = store.clone();
        let inside = Arc::clone(&inside);
        let overlaps = Arc::clone(&overlaps);
        writers.push(std::thread::spawn(move || {
            for _ in 0..64 {
                store
                    .with_branch_publish_lock("session:race", "branch:one", |_| {
                        if inside.fetch_add(1, Ordering::SeqCst) != 0 {
                            overlaps.fetch_add(1, Ordering::SeqCst);
                        }
                        std::thread::sleep(Duration::from_micros(50));
                        inside.fetch_sub(1, Ordering::SeqCst);
                        Ok(())
                    })
                    .expect("gate");
            }
        }));
    }
    for writer in writers {
        writer.join().expect("writer");
    }
    assert_eq!(
        overlaps.load(Ordering::SeqCst),
        0,
        "two writers held one branch's publication window at the same time"
    );
    assert!(
        store.branch_publish_gate_count() <= 1,
        "a released gate is not kept for its branch: {}",
        store.branch_publish_gate_count()
    );

    let _ = std::fs::remove_dir_all(&root);
}
