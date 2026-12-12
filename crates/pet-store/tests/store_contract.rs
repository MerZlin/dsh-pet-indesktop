//! Store contract tests: acceptance lifecycle, the durable→published ladder,
//! the lease, the format gate, and the four corruption shapes.
//!
//! Every test drives the real SQLite store in a temporary profile root; nothing
//! is mocked. Where a test needs damage it damages real bytes on disk.

use std::path::{Path, PathBuf};

use pet_kernel::canonical::payload_digest;
use pet_kernel::event::{Category, Stage};
use pet_kernel::ids::{DedupKey, Identity};
use pet_kernel::ports::AcceptOutcome;
use pet_kernel::{BlobRef, EventEnvelope, FsyncScope};
use pet_store::{schema, NewEvent, Store, StoreError, StoreOptions};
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
