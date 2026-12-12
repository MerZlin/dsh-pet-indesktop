//! `blob.read` and blob collection, ordered.
//!
//! A content address is readable only while some event of the profile references
//! it (`ipc-v1.md` §10: the reference check is what stops `blob.read` from being a
//! file read). Retention can delete the last event that references a digest at any
//! moment, so the two calls a read is made of — "is it referenced?" and "read the
//! bytes" — are one decision, not two:
//!
//! * if the read wins, it gets its bytes and the collection happens afterwards;
//! * if the collection wins, the read is told the digest is no longer referenced —
//!   a clean refusal — and never `blob_missing`, which is the storage fault for
//!   "a recorded reference lost its bytes".
//!
//! The tests below stop a thread inside each window with the store's failpoint
//! seams, so the order is observed rather than raced. `dim` pins the same window
//! from the other side: `crates/dim-agent-scheduler/src/engine.rs:275,388` keeps a
//! run out of retention while a report is still reading it, and only prunes after
//! the reader has finished (`:312-313`).
//!
//! **These four tests run one at a time** ([`serial`]). The seam registry is
//! process-global: a case that arms `BLOB_READ_AFTER_REFERENCE_CHECK` stops *every*
//! thread in the process that reaches it, including a reader belonging to a case
//! that never armed anything. Run in parallel, that produces an ordering failure in
//! a test whose own code is correct — measured at 1 failure in 20 runs, and 7 in 50
//! when two copies ran at once (`evidence/45/a7-limits/logs/repeat-race-before-*.log`).
//! Serialising is the smallest fix that keeps the seams honest; the alternative — a
//! child process per case — is what `retention_crash_window.rs` needs for a *kill*
//! probe, and buys nothing here. A new test in this file must take the same lock.

use std::path::{Path, PathBuf};
use std::sync::mpsc;
use std::sync::Arc;
use std::time::Duration;

use pet_kernel::event::Category;
use pet_kernel::ids::Identity;
use pet_kernel::time::now_epoch_millis;
use pet_store::{failpoint, NewEvent, RetentionPolicy, Store, StoreError, StoreOptions};
use serde_json::json;

/// Holds the whole process's seam registry for the duration of one test.
///
/// `failpoint::arm` is in-process and global by design (a shipped binary cannot be
/// talked into stopping at a seam), so two cases running at once trap each other's
/// threads. The lock is recovered rather than unwrapped: a case that panics while
/// holding it must not turn every later case into a poison error.
fn serial() -> std::sync::MutexGuard<'static, ()> {
    static LOCK: std::sync::OnceLock<std::sync::Mutex<()>> = std::sync::OnceLock::new();
    LOCK.get_or_init(|| std::sync::Mutex::new(()))
        .lock()
        .unwrap_or_else(|poison| poison.into_inner())
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-blob-read-race-{label}-{}-{}",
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

fn plain_event(identity: &Identity, name: &str) -> NewEvent {
    NewEvent::new(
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
    )
}

/// A settled turn whose newest record refers to a blob. The next settled turn is the
/// one that makes the older records count as overflow.
fn seed_two_settled_turns(store: &Store, referenced: &pet_kernel::BlobRef) -> pet_kernel::BlobRef {
    let other = store.put_blob(b"survives the pass").expect("put kept");

    let first = identity("session:s1", "branch:b1", "turn:t1");
    store
        .record_turn_start(&first, "turn:t1", Some("submission:s1"))
        .expect("turn start");
    let mut with_blob = plain_event(&first, "with-blob");
    with_blob.payload["outputRef"] = serde_json::to_value(referenced).expect("ref");
    store
        .append_events(vec![with_blob, plain_event(&first, "plain")])
        .expect("append first");
    store
        .publish_through("session:s1", "branch:b1", 3)
        .expect("publish first");
    store
        .record_turn_terminal("turn:t1", "completed", "event:terminal")
        .expect("settle first");

    let second = identity("session:s1", "branch:b1", "turn:t2");
    store
        .record_turn_start(&second, "turn:t2", Some("submission:s2"))
        .expect("turn start");
    let mut kept = plain_event(&second, "with-kept");
    kept.payload["outputRef"] = serde_json::to_value(&other).expect("ref");
    store.append_events(vec![kept]).expect("append second");
    store
        .publish_through("session:s1", "branch:b1", 4)
        .expect("publish second");
    store
        .record_turn_terminal("turn:t2", "completed", "event:terminal2")
        .expect("settle second");
    other
}

/// The product read path, as `blob.read` composes it.
///
/// Before the lease existed this was two calls — `blob_is_referenced`, then
/// `get_blob` — which is the sequence the red run recorded:
/// `evidence/45/d3-hardening/01-red-blob-read-race.log`. The fix puts one leased
/// call in its place; every assertion in this file is unchanged.
fn read_via_product_path(store: &Store, digest: &str) -> Result<Vec<u8>, StoreError> {
    match store.read_referenced_blob("profile:test", digest)? {
        pet_store::ReferencedBlob::Bytes(bytes) => Ok(bytes),
        pet_store::ReferencedBlob::Unreferenced => {
            Err(StoreError::IllegalState("blob_not_referenced".to_string()))
        }
    }
}

#[test]
fn a_read_inside_its_window_gets_its_bytes_before_the_collection_runs() {
    let _serial = serial();
    let root = temp_root("ordering");
    // One record survives per branch, so the two records of the first turn are the
    // overflow and the pass removes exactly them.
    let policy = RetentionPolicy::from_limits(1, 365 * 86_400).with_rows_per_pass(1_000);
    let store = open_with(&root, Some(policy));
    let doomed = store
        .put_blob(b"bytes a pruned record was the only reference to")
        .expect("put doomed");
    let kept = seed_two_settled_turns(&store, &doomed);

    let seam = failpoint::arm(failpoint::BLOB_READ_AFTER_REFERENCE_CHECK);

    // A client is inside `blob.read`: past its reference check, bytes not read yet.
    let reader = {
        let store = store.clone();
        let digest = doomed.digest.clone();
        std::thread::spawn(move || read_via_product_path(&store, &digest))
    };
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "the read reached the seam between its reference check and the bytes"
    );

    // A retention pass now wants the same digest. It may delete the rows — that is
    // committed before collection — but it may not take the bytes out from under a
    // read that has already been told they are this profile's content.
    let (prune_tx, prune_rx) = mpsc::channel();
    {
        let store = store.clone();
        std::thread::spawn(move || {
            let _ = prune_tx.send(store.prune());
        });
    }
    let completed_early = prune_rx.recv_timeout(Duration::from_secs(2)).ok();
    let early_note = completed_early.as_ref().map(|result| format!("{result:?}"));
    let bytes_still_there = store.blobs().exists(&doomed.digest);

    seam.release();
    let read = reader.join().expect("reader joins");
    let outcome = match completed_early {
        Some(outcome) => outcome,
        None => prune_rx
            .recv_timeout(Duration::from_secs(30))
            .expect("the pass finishes once the read is released"),
    }
    .expect("the pass itself succeeds");
    drop(seam);

    // One failure list rather than three asserts in a row: a red run has to show
    // every way the window broke, not just the first one.
    let mut breaches: Vec<String> = Vec::new();
    if let Some(note) = &early_note {
        breaches.push(format!(
            "the pass completed while the read was still inside its window: {note}"
        ));
    }
    if !bytes_still_there {
        breaches.push("the bytes were already gone while the read was inside its window".into());
    }
    match &read {
        Ok(bytes) => {
            if bytes != b"bytes a pruned record was the only reference to" {
                breaches.push(format!(
                    "the read returned {} bytes that are not the content",
                    bytes.len()
                ));
            }
        }
        Err(error) => breaches.push(format!(
            "a read that won its window must return the content, not a fault: {error:?}"
        )),
    }
    assert!(
        breaches.is_empty(),
        "a read and a collection of the same digest must be ordered: {}",
        breaches.join("; ")
    );
    // The lease defers the collection; it does not cancel it.
    assert_eq!(outcome.pruned_rows, 2, "{outcome:?}");
    assert_eq!(
        outcome.pruned_blobs, 1,
        "the unshared digest is collected once the read is done: {outcome:?}"
    );
    assert!(
        !store.blobs().exists(&doomed.digest),
        "the deferred collection still ran"
    );
    assert!(
        store.blobs().exists(&kept.digest),
        "a digest a surviving record still references is never collected"
    );
}

#[test]
fn a_collection_that_won_its_window_is_a_clean_refusal_not_a_storage_fault() {
    let _serial = serial();
    let root = temp_root("collect-first");
    let policy = RetentionPolicy::from_limits(1, 365 * 86_400).with_rows_per_pass(1_000);
    let store = open_with(&root, Some(policy));
    let doomed = store
        .put_blob(b"collected before the read asked")
        .expect("put doomed");
    let _kept = seed_two_settled_turns(&store, &doomed);

    let seam = failpoint::arm(failpoint::RETENTION_BEFORE_BLOB_REMOVE);
    let (prune_tx, prune_rx) = mpsc::channel();
    {
        let store = store.clone();
        std::thread::spawn(move || {
            let _ = prune_tx.send(store.prune());
        });
    }
    // Held here even before the fix, because the collection loop reaches this seam
    // after the delete transaction committed and before the bytes go.
    if seam.wait_hit(Duration::from_secs(10)) {
        let (read_tx, read_rx) = mpsc::channel();
        {
            let store = store.clone();
            let digest = doomed.digest.clone();
            std::thread::spawn(move || {
                let _ = read_tx.send(read_via_product_path(&store, &digest));
            });
        }
        // Either the read waits for the collection (leased) or it answers from the
        // committed rows (unleased) — both are orderings; a storage fault is not.
        let early = read_rx.recv_timeout(Duration::from_millis(500)).ok();
        if let Some(early) = &early {
            assert!(
                matches!(early, Err(StoreError::IllegalState(_))),
                "unreferenced is a refusal, not `blob_missing`: {early:?}"
            );
        }
        seam.release();
        let read = match early {
            Some(read) => read,
            None => read_rx
                .recv_timeout(Duration::from_secs(30))
                .expect("the read answers once the collection is done"),
        };
        assert!(
            matches!(read, Err(StoreError::IllegalState(_))),
            "the digest is no longer referenced, so the read is refused: {read:?}"
        );
        let outcome = prune_rx
            .recv_timeout(Duration::from_secs(30))
            .expect("the pass finishes")
            .expect("the pass succeeds");
        assert_eq!(outcome.pruned_blobs, 1, "{outcome:?}");
    } else {
        drop(seam);
        let outcome = prune_rx
            .recv_timeout(Duration::from_secs(30))
            .expect("the pass finishes")
            .expect("the pass succeeds");
        panic!("the collection never reached the seam: {outcome:?}");
    }
}

#[test]
fn concurrent_reads_and_passes_never_report_a_missing_blob() {
    let _serial = serial();
    let root = temp_root("stress");
    let policy = RetentionPolicy::from_limits(1, 365 * 86_400).with_rows_per_pass(1_000);
    let store = open_with(&root, Some(policy));
    // Twenty digests, each referenced only by a record the pass removes, plus twenty
    // records that survive it: a read of any of them races the same collection.
    let mut old_refs = Vec::new();
    for index in 0..20 {
        let blob = store
            .put_blob(format!("old bytes {index}").as_bytes())
            .expect("put old");
        old_refs.push(blob);
    }
    let first = identity("session:s1", "branch:b1", "turn:t1");
    store
        .record_turn_start(&first, "turn:t1", Some("submission:s1"))
        .expect("turn start");
    let mut events = Vec::new();
    for (index, blob) in old_refs.iter().enumerate() {
        let mut event = plain_event(&first, &format!("old-{index:03}"));
        event.payload["outputRef"] = serde_json::to_value(blob).expect("ref");
        events.push(event);
    }
    store.append_events(events).expect("append old");
    store
        .publish_through("session:s1", "branch:b1", 20)
        .expect("publish old");
    store
        .record_turn_terminal("turn:t1", "completed", "event:terminal")
        .expect("settle");
    let second = identity("session:s1", "branch:b1", "turn:t2");
    store
        .record_turn_start(&second, "turn:t2", Some("submission:s2"))
        .expect("turn start");
    store
        .append_events(vec![plain_event(&second, "kept")])
        .expect("append kept");
    store
        .publish_through("session:s1", "branch:b1", 21)
        .expect("publish kept");
    store
        .record_turn_terminal("turn:t2", "completed", "event:terminal2")
        .expect("settle second");

    let digests: Arc<Vec<String>> = Arc::new(old_refs.iter().map(|b| b.digest.clone()).collect());
    let stop = Arc::new(std::sync::atomic::AtomicBool::new(false));
    let reader = {
        let store = store.clone();
        let digests = Arc::clone(&digests);
        let stop = Arc::clone(&stop);
        std::thread::spawn(move || {
            let mut observed: Vec<String> = Vec::new();
            let mut round = 0usize;
            while !stop.load(std::sync::atomic::Ordering::SeqCst) || round < 200 {
                let digest = &digests[round % digests.len()];
                match read_via_product_path(&store, digest) {
                    Ok(bytes) => assert_eq!(
                        bytes,
                        format!("old bytes {}", round % digests.len()).as_bytes(),
                        "a read never returns another digest's bytes"
                    ),
                    Err(StoreError::IllegalState(_)) => {}
                    Err(other) => observed.push(format!("{other:?}")),
                }
                round += 1;
            }
            observed
        })
    };
    for _ in 0..6 {
        store.prune().expect("a pass succeeds");
    }
    stop.store(true, std::sync::atomic::Ordering::SeqCst);
    let faults = reader.join().expect("reader joins");
    assert!(
        faults.is_empty(),
        "a read that loses its window must be refused as unreferenced, never as a \
         storage fault: {faults:?}"
    );
    assert!(
        !store
            .read_all_events("session:s1", "branch:b1")
            .expect("read")
            .is_empty(),
        "the surviving turn is still there"
    );
}

#[test]
fn a_rejected_read_leaks_no_lease_and_collection_still_runs() {
    let _serial = serial();
    let root = temp_root("bad-input");
    let policy = RetentionPolicy::from_limits(1, 365 * 86_400).with_rows_per_pass(1_000);
    let store = open_with(&root, Some(policy));
    let doomed = store
        .put_blob(b"content a rejected read must not pin")
        .expect("put doomed");
    let _kept = seed_two_settled_turns(&store, &doomed);

    // Not a digest: rejected before any lease is recorded under it.
    assert!(
        store
            .read_referenced_blob("profile:test", "not-a-digest")
            .is_err(),
        "a non-digest is a caller error, not a read"
    );
    // A digest that is not this store's profile: the lease is taken and then the
    // reference rule refuses, so the drop path is what has to release it.
    assert!(
        store
            .read_referenced_blob("profile:other", &doomed.digest)
            .is_err(),
        "another profile's digest is refused"
    );
    // The read that does win still gets its content, which proves the refused calls
    // left nothing claimed.
    assert_eq!(
        read_via_product_path(&store, &doomed.digest).expect("the valid read still works"),
        b"content a rejected read must not pin",
    );
    // And collection still happens: a leaked claim would block this pass forever.
    let outcome = store.prune().expect("the pass still runs");
    assert_eq!(outcome.pruned_rows, 2, "{outcome:?}");
    assert_eq!(
        outcome.pruned_blobs, 1,
        "the orphan is still collected: {outcome:?}"
    );
    assert!(!store.blobs().exists(&doomed.digest));
}
