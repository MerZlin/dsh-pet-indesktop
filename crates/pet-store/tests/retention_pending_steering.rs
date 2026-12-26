//! Retention blob collection against pending steering text.
//!
//! A pending steering row names a text blob that recovery must still read, while the
//! old event that shared the same content-addressed digest can already be eligible
//! for retention. Collection therefore has to see `pending` steering rows as live
//! references, and the put that produced the text has to be held by its owner from
//! the write until the pending row's commit — including when the reference probe
//! already ran before either landed, and when an unrelated record names the same
//! digest in between.

use std::path::{Path, PathBuf};
use std::sync::mpsc;
use std::time::Duration;

use pet_kernel::event::Category;
use pet_kernel::ids::{DedupKey, Identity};
use pet_kernel::time::{now_epoch_millis, now_rfc3339_millis};
use pet_kernel::BlobRef;
use pet_store::{
    failpoint, BlobPut, NewEvent, PendingSteeringSave, RetentionPolicy, Store, StoreOptions,
    PENDING_STEERING_DRAINED, PENDING_STEERING_PENDING,
};
use serde_json::json;

const PROFILE: &str = "profile:test";
const BRANCH: &str = "branch:main";

/// Seam tests share one process-global failpoint registry.
fn serial() -> std::sync::MutexGuard<'static, ()> {
    static LOCK: std::sync::OnceLock<std::sync::Mutex<()>> = std::sync::OnceLock::new();
    LOCK.get_or_init(|| std::sync::Mutex::new(()))
        .lock()
        .unwrap_or_else(|poison| poison.into_inner())
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-retention-pending-steering-{label}-{}-{}",
        std::process::id(),
        now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("create temp root");
    root
}

fn open_with_policy(root: &Path) -> Store {
    let policy = RetentionPolicy::from_limits(1, 365 * 86_400).with_rows_per_pass(1_000);
    let mut options = StoreOptions::new(root, PROFILE, "instance:writer", 1);
    options.retention = Some(policy);
    Store::open(options).expect("store opens")
}

fn identity(session: &str, turn: &str) -> Identity {
    Identity::new(
        PROFILE,
        "instance:writer",
        1,
        "backend:local-harness",
        session,
        BRANCH,
    )
    .with_turn(turn)
}

fn plain_event(event_identity: &Identity, name: &str) -> NewEvent {
    NewEvent::new(
        format!("event:{name}"),
        Category::UserIntent,
        event_identity,
        json!({
            "submissionId": "submission:old",
            "acceptanceReceiptRef": "receipt:old",
            "intentKind": "user_message",
            "sourceKind": "cli",
            "payloadDigest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
            "canonicalizationVersion": "g1-cjson-v1",
        }),
    )
}

/// A settled turn with two published records; the one-record window deletes the
/// first record, which is the only event reference to `blob`.
fn seed_old_turn(store: &Store, session: &str, blob: &BlobRef) {
    let old = identity(session, "turn:old");
    store
        .record_turn_start(&old, "turn:old", Some("submission:old"))
        .expect("turn start");
    let mut with_blob = plain_event(&old, "old-with-blob");
    with_blob.payload["outputRef"] = serde_json::to_value(blob).expect("blob ref");
    let written = store
        .append_events(vec![with_blob, plain_event(&old, "old-plain")])
        .expect("append old turn");
    let through = written.last().expect("written").sequence;
    store
        .publish_through(session, BRANCH, through)
        .expect("publish old turn");
    store
        .record_turn_terminal("turn:old", "completed", "event:terminal-old")
        .expect("settle old turn");
}

fn save_pending(store: &Store, session: &str, submission: &str, blob: &BlobRef) -> DedupKey {
    let identity = identity(session, "turn:new");
    let dedup = DedupKey::from_identity(&identity, submission);
    let record = store
        .save_pending_steering(PendingSteeringSave {
            dedup: dedup.clone(),
            target_turn_id: "turn:new".to_string(),
            receipt_id: format!("receipt:{}", submission.replace(':', "-")),
            accepted_at: now_rfc3339_millis(),
            payload_digest:
                "sha256:0000000000000000000000000000000000000000000000000000000000000000"
                    .to_string(),
            content_ref: blob.clone(),
            source_kind: "ui".to_string(),
            machine_subtype: None,
        })
        .expect("save pending");
    assert_eq!(record.state, PENDING_STEERING_PENDING);
    dedup
}

/// The pending save that owns its text: the put's claim ends with this commit.
fn save_pending_owned(
    store: &Store,
    session: &str,
    submission: &str,
    content: BlobPut,
) -> DedupKey {
    let identity = identity(session, "turn:new");
    let dedup = DedupKey::from_identity(&identity, submission);
    let reference = content.reference().clone();
    let record = store
        .save_pending_steering_owned(
            PendingSteeringSave {
                dedup: dedup.clone(),
                target_turn_id: "turn:new".to_string(),
                receipt_id: format!("receipt:{}", submission.replace(':', "-")),
                accepted_at: now_rfc3339_millis(),
                payload_digest:
                    "sha256:0000000000000000000000000000000000000000000000000000000000000000"
                        .to_string(),
                content_ref: reference,
                source_kind: "ui".to_string(),
                machine_subtype: None,
            },
            content,
        )
        .expect("save pending");
    assert_eq!(record.state, PENDING_STEERING_PENDING);
    dedup
}

fn pending_save_for(
    session: &str,
    submission: &str,
    blob: &BlobRef,
) -> (DedupKey, PendingSteeringSave) {
    let identity = identity(session, "turn:new");
    let dedup = DedupKey::from_identity(&identity, submission);
    let save = PendingSteeringSave {
        dedup: dedup.clone(),
        target_turn_id: "turn:new".to_string(),
        receipt_id: format!("receipt:{}", submission.replace(':', "-")),
        accepted_at: now_rfc3339_millis(),
        payload_digest: "sha256:0000000000000000000000000000000000000000000000000000000000000000"
            .to_string(),
        content_ref: blob.clone(),
        source_kind: "ui".to_string(),
        machine_subtype: None,
    };
    (dedup, save)
}

#[test]
fn a_pending_steering_row_keeps_its_content_blob_from_collection() {
    let root = temp_root("pending-before-gc");
    let store = open_with_policy(&root);
    let text = b"shared steering text the old event also named";
    let blob = store.put_blob(text).expect("put blob");
    seed_old_turn(&store, "session:old", &blob);
    save_pending(&store, "session:new", "submission:pending-1", &blob);

    assert!(store
        .blob_is_referenced(PROFILE, &blob.digest)
        .expect("reference probe"));
    let outcome = store.prune().expect("prune");
    assert!(outcome.pruned_rows >= 1, "{outcome:?}");
    assert_eq!(
        outcome.pruned_blobs, 0,
        "the pending steering row still names the digest: {outcome:?}"
    );
    assert!(outcome.kept_blobs >= 1, "{outcome:?}");
    assert!(store.blobs().exists(&blob.digest));
    assert_eq!(store.get_blob(&blob.digest).expect("bytes"), text);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn collection_that_removed_the_blob_before_the_steering_put_is_followed_by_a_fresh_put() {
    let root = temp_root("gc-before-pending");
    let store = open_with_policy(&root);
    let text = b"steering text that arrives after the old blob was collected";
    let blob = store.put_blob(text).expect("put blob");
    seed_old_turn(&store, "session:old", &blob);

    let outcome = store.prune().expect("prune");
    assert!(outcome.pruned_rows >= 1, "{outcome:?}");
    assert_eq!(outcome.pruned_blobs, 1, "{outcome:?}");
    assert!(!store.blobs().exists(&blob.digest));

    // The steering side puts the same text again and commits its pending row.
    let content = store.put_blob(text).expect("put steering blob");
    assert_eq!(content.digest, blob.digest);
    assert!(store.blobs().exists(&blob.digest));
    save_pending(&store, "session:new", "submission:pending-1", &content);
    assert!(store
        .blob_is_referenced(PROFILE, &blob.digest)
        .expect("reference probe"));
    assert_eq!(store.get_blob(&blob.digest).expect("bytes"), text);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn an_uncommitted_put_keeps_its_blob_when_collection_probed_before_it_landed() {
    let _serial = serial();
    let root = temp_root("probe-before-put");
    let store = open_with_policy(&root);
    let text = b"steering text put while collection was paused";
    let blob = store.put_blob(text).expect("put blob");
    seed_old_turn(&store, "session:old", &blob);

    let seam = failpoint::arm(failpoint::RETENTION_BEFORE_BLOB_REMOVE);
    let (prune_tx, prune_rx) = mpsc::channel();
    {
        let store = store.clone();
        std::thread::spawn(move || {
            let _ = prune_tx.send(store.prune());
        });
    }
    assert!(
        seam.wait_hit(Duration::from_secs(30)),
        "collection reached its seam"
    );

    // The collection already probed and found nothing; the steering put lands now,
    // before the pending row is committed, and its owner holds it.
    let content = store.put_blob_owned(text).expect("put steering blob");
    assert_eq!(content.digest(), blob.digest);
    seam.release();
    let outcome = prune_rx
        .recv_timeout(Duration::from_secs(30))
        .expect("prune finishes")
        .expect("prune succeeds");
    drop(seam);

    assert_eq!(
        outcome.pruned_blobs, 0,
        "the uncommitted put's owner protects the digest: {outcome:?}"
    );
    assert!(outcome.kept_blobs >= 1, "{outcome:?}");
    assert!(store.blobs().exists(&blob.digest));
    assert_eq!(store.get_blob(&blob.digest).expect("bytes"), text);

    save_pending_owned(&store, "session:new", "submission:pending-1", content);
    assert!(store
        .blob_is_referenced(PROFILE, &blob.digest)
        .expect("probe"));
    assert!(store.blobs().exists(&blob.digest));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_pending_commit_that_lands_while_collection_was_paused_keeps_the_blob() {
    let _serial = serial();
    let root = temp_root("probe-before-commit");
    let store = open_with_policy(&root);
    let text = b"steering text whose pending row commits during collection";
    let content = store.put_blob_owned(text).expect("put steering blob");
    seed_old_turn(&store, "session:old", content.reference());

    let seam = failpoint::arm(failpoint::RETENTION_BEFORE_BLOB_REMOVE);
    let (prune_tx, prune_rx) = mpsc::channel();
    {
        let store = store.clone();
        std::thread::spawn(move || {
            let _ = prune_tx.send(store.prune());
        });
    }
    assert!(seam.wait_hit(Duration::from_secs(30)));

    let dedup = save_pending_owned(&store, "session:new", "submission:pending-1", content);
    seam.release();
    let outcome = prune_rx
        .recv_timeout(Duration::from_secs(30))
        .expect("prune finishes")
        .expect("prune succeeds");
    drop(seam);

    assert_eq!(
        outcome.pruned_blobs, 0,
        "the pending row committed after the probe still keeps the blob: {outcome:?}"
    );
    assert!(outcome.kept_blobs >= 1, "{outcome:?}");
    let reference = store
        .pending_steering(&dedup)
        .expect("read pending")
        .expect("row")
        .content_ref;
    assert!(store.blobs().exists(&reference.digest));
    assert!(store
        .blob_is_referenced(PROFILE, &reference.digest)
        .expect("probe"));
    assert_eq!(
        store
            .pending_steering(&dedup)
            .expect("read pending")
            .expect("row")
            .state,
        PENDING_STEERING_PENDING
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn two_puts_naming_one_digest_twice_leave_nothing_protected() {
    let root = temp_root("double-put-double-ref");
    let store = open_with_policy(&root);
    let text = b"text both the output and the proof name";
    let first = store.put_blob(text).expect("first put");
    let second = store.put_blob(text).expect("second put");
    assert_eq!(first.digest, second.digest);

    let old = identity("session:old", "turn:old");
    store
        .record_turn_start(&old, "turn:old", Some("submission:old"))
        .expect("turn start");
    let mut with_two_refs = plain_event(&old, "old-with-both");
    with_two_refs.payload["outputRef"] = serde_json::to_value(&first).expect("ref");
    with_two_refs.payload["proofRef"] = serde_json::to_value(&second).expect("ref");
    let written = store
        .append_events(vec![with_two_refs, plain_event(&old, "old-plain")])
        .expect("append old turn");
    let through = written.last().expect("written").sequence;
    store
        .publish_through("session:old", BRANCH, through)
        .expect("publish");
    store
        .record_turn_terminal("turn:old", "completed", "event:terminal-old")
        .expect("settle old turn");

    let outcome = store.prune().expect("prune");
    assert!(outcome.pruned_rows >= 1, "{outcome:?}");
    assert_eq!(
        outcome.pruned_blobs, 1,
        "no live row or owner names the digest any more: {outcome:?}"
    );
    assert!(!store.blobs().exists(&first.digest));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn draining_the_pending_steering_releases_the_blob_to_collection() {
    let root = temp_root("drained-release");
    let store = open_with_policy(&root);
    let text = b"steering text whose pending row is drained before retention";
    let content = store.put_blob_owned(text).expect("put steering blob");
    let digest = content.digest().to_string();
    seed_old_turn(&store, "session:old", content.reference());
    let dedup = save_pending_owned(&store, "session:new", "submission:pending-1", content);
    store
        .resolve_pending_steering(&dedup, PENDING_STEERING_DRAINED, None)
        .expect("resolve drained");

    let outcome = store.prune().expect("prune");
    assert!(outcome.pruned_rows >= 1, "{outcome:?}");
    assert_eq!(
        outcome.pruned_blobs, 1,
        "a drained pending row is no longer a live reference: {outcome:?}"
    );
    assert!(!store.blobs().exists(&digest));
    assert_eq!(
        store
            .pending_steering(&dedup)
            .expect("read pending")
            .expect("row")
            .state,
        PENDING_STEERING_DRAINED
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// A settled turn whose older record names `blob`; the one-record window makes that
/// record eligible, so a pass probes the digest and nothing of this turn survives to
/// reference it.
fn seed_settled_turn_naming(store: &Store, session: &str, turn: &str, blob: &BlobRef, label: &str) {
    let turn_identity = identity(session, turn);
    store
        .record_turn_start(&turn_identity, turn, Some(&format!("submission:{label}")))
        .expect("turn start");
    let mut naming = plain_event(&turn_identity, &format!("{label}-names-digest"));
    naming.payload["outputRef"] = serde_json::to_value(blob).expect("ref");
    let written = store
        .append_events(vec![
            naming,
            plain_event(&turn_identity, &format!("{label}-plain")),
        ])
        .expect("append naming turn");
    let through = written.last().expect("written").sequence;
    store
        .publish_through(session, BRANCH, through)
        .expect("publish naming turn");
    store
        .record_turn_terminal(turn, "completed", &format!("event:terminal-{label}"))
        .expect("settle naming turn");
}

/// A settled turn whose terminal record names `blob` as its partial results, followed
/// by a newer settled turn: the `one-record` window then prunes the terminal record, so
/// the digest is left with no surviving log reference.
fn seed_prunable_terminal_naming(
    store: &Store,
    session: &str,
    turn: &str,
    blob: &BlobRef,
    label: &str,
) {
    let turn_identity = identity(session, turn);
    store
        .record_turn_start(&turn_identity, turn, Some(&format!("submission:{label}")))
        .expect("turn start");
    let written = store
        .append_events(vec![NewEvent::new(
            format!("event:terminal-{label}"),
            Category::TurnTerminal,
            &turn_identity,
            json!({
                "turnId": turn,
                "terminalState": "failed",
                "reasonCodes": [{"code": "provider_error", "detail": "scripted provider fault"}],
                "finalizationAttempts": 0,
                "partialResultsRef": blob,
            }),
        )])
        .expect("append terminal record");
    store
        .publish_through(session, BRANCH, written[0].sequence)
        .expect("publish terminal record");
    store
        .record_turn_terminal(turn, "failed", &format!("event:terminal-{label}"))
        .expect("settle naming turn");

    let later = format!("{label}-later");
    let later_identity = identity(session, &format!("turn:{later}"));
    store
        .record_turn_start(
            &later_identity,
            &format!("turn:{later}"),
            Some(&format!("submission:{later}")),
        )
        .expect("later turn start");
    let written = store
        .append_events(vec![plain_event(&later_identity, &later)])
        .expect("append later turn");
    store
        .publish_through(session, BRANCH, written[0].sequence)
        .expect("publish later turn");
    store
        .record_turn_terminal(
            &format!("turn:{later}"),
            "completed",
            &format!("event:terminal-{later}"),
        )
        .expect("settle later turn");
}

#[test]
fn a_third_party_record_naming_the_same_digest_does_not_end_the_pending_lease() {
    let root = temp_root("third-party-ref");
    let store = open_with_policy(&root);
    let text = b"steering text a settled record of another turn also names";
    let content = store.put_blob_owned(text).expect("put steering blob");
    let reference = content.reference().clone();
    let digest = reference.digest.clone();

    // Another turn's settled terminal record names the same digest through
    // `partialResultsRef`, and the pass below prunes it: after that removal no log row
    // references the digest, so only the put's owner decides whether the bytes stay. A
    // record naming a digest is a reference, never a claim on somebody else's put.
    seed_prunable_terminal_naming(&store, "session:other", "turn:other", &reference, "other");

    let outcome = store.prune().expect("prune");
    assert!(outcome.pruned_rows >= 1, "{outcome:?}");
    assert!(
        !store.blob_is_referenced(PROFILE, &digest).expect("probe"),
        "the pass removed the terminal record that named the digest"
    );
    assert_eq!(
        outcome.pruned_blobs, 0,
        "the pending put's owner still holds the digest: {outcome:?}"
    );
    assert!(outcome.kept_blobs >= 1, "{outcome:?}");
    assert!(store.blobs().exists(&digest));

    // The pending row commits and takes the reference over; draining it, then pruning
    // the last record that named the digest, releases the bytes.
    let dedup = save_pending_owned(&store, "session:new", "submission:pending-1", content);
    assert!(store.blob_is_referenced(PROFILE, &digest).expect("probe"));
    store
        .resolve_pending_steering(&dedup, PENDING_STEERING_DRAINED, None)
        .expect("drain pending");
    seed_settled_turn_naming(&store, "session:late", "turn:late", &reference, "late");

    let outcome = store.prune().expect("prune");
    assert!(outcome.pruned_rows >= 1, "{outcome:?}");
    assert_eq!(
        outcome.pruned_blobs, 1,
        "a drained row and a spent claim leave nothing protected: {outcome:?}"
    );
    assert!(!store.blobs().exists(&digest));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn an_abandoned_put_is_released() {
    let root = temp_root("abandoned-put");
    let store = open_with_policy(&root);
    let text = b"steering text whose request was dropped before saving";
    let content = store.put_blob_owned(text).expect("put steering blob");
    let digest = content.digest().to_string();
    let reference = content.reference().clone();
    drop(content);

    seed_settled_turn_naming(
        &store,
        "session:old",
        "turn:old",
        &reference,
        "old-abandoned",
    );

    let outcome = store.prune().expect("prune");
    assert!(outcome.pruned_rows >= 1, "{outcome:?}");
    assert_eq!(
        outcome.pruned_blobs, 1,
        "a dropped handle releases its claim: {outcome:?}"
    );
    assert!(!store.blobs().exists(&digest));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_rejected_pending_save_ends_the_put_claim() {
    let root = temp_root("rejected-save");
    let store = open_with_policy(&root);
    let content = store
        .put_blob_owned(b"correction for another text")
        .expect("put steering blob");
    let digest = content.digest().to_string();
    let reference = content.reference().clone();
    let other = store
        .put_blob(b"the text the save actually names")
        .expect("put other");

    let (_, save) = pending_save_for("session:new", "submission:pending-1", &other);
    let error = store
        .save_pending_steering_owned(save, content)
        .expect_err("a save that names a different digest is refused");
    assert_eq!(error.code(), "illegal_state");

    seed_settled_turn_naming(
        &store,
        "session:old",
        "turn:old",
        &reference,
        "old-rejected",
    );

    let outcome = store.prune().expect("prune");
    assert!(outcome.pruned_rows >= 1, "{outcome:?}");
    assert_eq!(
        outcome.pruned_blobs, 1,
        "a refused save ends the claim with itself: {outcome:?}"
    );
    assert!(!store.blobs().exists(&digest));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_compat_pending_save_leaves_no_permanent_protection() {
    let root = temp_root("compat-no-leak");
    let store = open_with_policy(&root);
    let text = b"ordinary UI text the compat entry point saves";
    let blob = store.put_blob(text).expect("put blob");
    let dedup = save_pending(&store, "session:new", "submission:pending-1", &blob);
    store
        .resolve_pending_steering(&dedup, PENDING_STEERING_DRAINED, None)
        .expect("resolve drained");
    seed_settled_turn_naming(&store, "session:old", "turn:old", &blob, "old-compat");

    let outcome = store.prune().expect("prune");
    assert!(outcome.pruned_rows >= 1, "{outcome:?}");
    assert_eq!(
        outcome.pruned_blobs, 1,
        "an ordinary UI request leaves no claim behind: {outcome:?}"
    );
    assert!(!store.blobs().exists(&blob.digest));
    let _ = std::fs::remove_dir_all(&root);
}
