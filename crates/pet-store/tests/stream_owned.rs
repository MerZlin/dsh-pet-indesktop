//! `Store::put_stream_owned`: a stream whose digest stays owned until its record commits.
//!
//! The streaming write lands at a temporary path, hashes, takes the ownership lease over the
//! digest, and only then renames to the content address — so the bytes are never reachable
//! without an owner, and never held whole in memory. These tests pin the five windows that
//! matter: a normal stream, a read that fails mid-stream (no bytes at the address, no claim),
//! a commit that never happens (the drop releases), a third-party record naming the same digest
//! (a reference, not an adoption), and a collector paused before removal while the stream lands.

use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::mpsc;
use std::time::Duration;

use pet_kernel::canonical::sha256_digest;
use pet_kernel::event::Category;
use pet_kernel::ids::Identity;
use pet_kernel::time::now_epoch_millis;
use pet_store::{failpoint, NewEvent, RetentionPolicy, Store, StoreOptions};
use serde_json::json;

const PROFILE: &str = "profile:stream";
const BRANCH: &str = "branch:main";

fn serial() -> std::sync::MutexGuard<'static, ()> {
    static LOCK: std::sync::OnceLock<std::sync::Mutex<()>> = std::sync::OnceLock::new();
    LOCK.get_or_init(|| std::sync::Mutex::new(()))
        .lock()
        .unwrap_or_else(|poison| poison.into_inner())
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-stream-owned-{label}-{}-{}",
        std::process::id(),
        now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("temp root");
    root
}

fn open_with_policy(root: &Path) -> Store {
    let policy = RetentionPolicy::from_limits(1, 365 * 86_400).with_rows_per_pass(1_000);
    let mut options = StoreOptions::new(root, PROFILE, "instance:stream", 1);
    options.retention = Some(policy);
    Store::open(options).expect("store opens")
}

fn identity(turn: &str) -> Identity {
    Identity::new(
        PROFILE,
        "instance:stream",
        1,
        "backend:test",
        "session:stream",
        BRANCH,
    )
    .with_turn(turn)
}

fn plain_event(id: &Identity, name: &str) -> NewEvent {
    NewEvent::new(
        format!("event:{name}"),
        Category::UserIntent,
        id,
        json!({
            "submissionId": "submission:stream",
            "acceptanceReceiptRef": "receipt:stream",
            "intentKind": "user_message",
            "sourceKind": "cli",
            "payloadDigest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
            "canonicalizationVersion": "g1-cjson-v1",
        }),
    )
}

/// A settled turn whose older record names `blob`; the one-event window makes a pass remove
/// that record and probe the digest for collection.
fn seed_prunable_naming(store: &Store, label: &str, blob: &pet_kernel::BlobRef) {
    let turn = format!("turn:{label}");
    let id = identity(&turn);
    store
        .record_turn_start(&id, &turn, Some(&format!("submission:{label}")))
        .expect("turn start");
    let mut naming = plain_event(&id, &format!("{label}-names"));
    naming.payload["outputRef"] = serde_json::to_value(blob).expect("blob ref");
    let written = store
        .append_events(vec![naming, plain_event(&id, &format!("{label}-plain"))])
        .expect("append naming turn");
    let through = written.last().expect("written").sequence;
    store
        .publish_through("session:stream", BRANCH, through)
        .expect("publish naming turn");
    store
        .record_turn_terminal(&turn, "completed", &format!("event:terminal-{label}"))
        .expect("settle naming turn");
}

/// A reader that hands back `prefix` bytes and then fails, standing in for a stream that dies.
struct DiesAfter {
    prefix: Vec<u8>,
    sent: bool,
}

impl Read for DiesAfter {
    fn read(&mut self, buffer: &mut [u8]) -> std::io::Result<usize> {
        if !self.sent {
            self.sent = true;
            let take = self.prefix.len().min(buffer.len());
            buffer[..take].copy_from_slice(&self.prefix[..take]);
            // Hand the bytes back on this call; error on the next one.
            return Ok(take);
        }
        Err(std::io::Error::new(
            std::io::ErrorKind::BrokenPipe,
            "the producer died mid-stream",
        ))
    }
}

fn temp_files(root: &Path) -> usize {
    std::fs::read_dir(root.join("blobs").join("tmp"))
        .map(|entries| entries.count())
        .unwrap_or(0)
}

#[test]
fn a_streamed_blob_keeps_its_digest_byte_count_and_no_preview_until_adopted() {
    let root = temp_root("normal");
    let store = open_with_policy(&root);
    let text = b"a whole stream that lands under its own digest".to_vec();
    let mut reader: &[u8] = &text;
    let put = store.put_stream_owned(&mut reader).expect("stream lands");

    assert_eq!(put.digest(), sha256_digest(&text));
    assert_eq!(put.reference().total_bytes, text.len() as u64);
    assert_eq!(
        put.reference().preview,
        None,
        "a stream is not held to preview from, matching put_stream"
    );
    assert_eq!(store.get_blob(put.digest()).expect("bytes"), text);
    // No record names it yet, so a pass keeps it only because the claim does.
    seed_prunable_naming(&store, "normal", put.reference());
    let outcome = store.prune().expect("prune");
    assert!(outcome.pruned_rows >= 1, "{outcome:?}");
    assert_eq!(outcome.pruned_blobs, 0, "the claim holds it: {outcome:?}");

    // The record committed: adopting hands the digest over. A commit that names it is now the
    // reference, and a pass keeps it as a reference rather than as a claim.
    put.adopt();
    seed_prunable_naming(
        &store,
        "after-adopt",
        &pet_kernel::BlobRef::from_digest(&sha256_digest(&text), text.len() as u64, None),
    );
    assert!(store
        .blob_is_referenced(PROFILE, &sha256_digest(&text))
        .expect("probe"));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_stream_that_fails_mid_read_leaves_no_bytes_and_no_claim() {
    let root = temp_root("read-fails");
    let store = open_with_policy(&root);
    let mut reader = DiesAfter {
        prefix: b"the bytes that arrived before the pipe broke".to_vec(),
        sent: false,
    };
    let result = store.put_stream_owned(&mut reader);
    assert!(result.is_err(), "a stream that died mid-read is an error");
    // Nothing reached a content address and no temporary file was leaked.
    for digest in [
        sha256_digest(b""),
        sha256_digest(b"the bytes that arrived before the pipe broke"),
    ] {
        assert!(
            !store.blobs().exists(&digest),
            "no partial stream is reachable at {digest}"
        );
    }
    assert_eq!(temp_files(&root), 0, "the temporary file is cleaned up");

    // The bytes are still lands-able once the whole stream exists.
    let full = b"the bytes that arrived before the pipe broke";
    let mut reader: &[u8] = full;
    assert!(store.put_stream_owned(&mut reader).is_ok());
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_stream_whose_commit_never_happens_is_released_on_drop() {
    let root = temp_root("no-commit");
    let store = open_with_policy(&root);
    let text = b"a stream whose append failed";
    let mut reader: &[u8] = text;
    let put = store.put_stream_owned(&mut reader).expect("stream lands");
    let digest = put.digest().to_string();

    seed_prunable_naming(&store, "first", put.reference());
    let outcome = store.prune().expect("prune");
    assert_eq!(outcome.pruned_blobs, 0, "the claim holds it: {outcome:?}");

    // The append failed: the caller drops the handle instead of adopting it.
    drop(put);
    seed_prunable_naming(
        &store,
        "second",
        &pet_kernel::BlobRef::from_digest(&digest, text.len() as u64, None),
    );
    let outcome = store.prune().expect("prune");
    assert!(outcome.pruned_rows >= 1, "{outcome:?}");
    assert_eq!(
        outcome.pruned_blobs, 1,
        "an abandoned stream claim pins nothing: {outcome:?}"
    );
    assert!(!store.blobs().exists(&digest));
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_third_party_record_naming_the_streamed_digest_does_not_end_the_claim() {
    let root = temp_root("third-party");
    let store = open_with_policy(&root);
    let text = b"a stream another turn's settled record also names";
    let mut reader: &[u8] = text;
    let put = store.put_stream_owned(&mut reader).expect("stream lands");
    let reference = put.reference().clone();
    let digest = put.digest().to_string();

    // Another turn's settled terminal names the same digest; the pass removes it. After that
    // no record references the digest, so only the stream's claim decides the bytes.
    seed_prunable_naming(&store, "other", &reference);
    let outcome = store.prune().expect("prune");
    assert!(outcome.pruned_rows >= 1, "{outcome:?}");
    assert!(
        !store.blob_is_referenced(PROFILE, &digest).expect("probe"),
        "the record that named the digest was removed"
    );
    assert_eq!(
        outcome.pruned_blobs, 0,
        "a reference is not an adoption of the stream's claim: {outcome:?}"
    );
    assert!(store.blobs().exists(&digest));
    put.adopt();
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_stream_landing_while_collection_is_paused_keeps_its_bytes() {
    let _serial = serial();
    let root = temp_root("paused-collector");
    let store = open_with_policy(&root);
    let text = b"a stream that lands while a collection is paused before removal";
    let reference = pet_kernel::BlobRef::from_digest(&sha256_digest(text), text.len() as u64, None);
    // Seed a record naming the same digest so the paused pass is about to remove that digest.
    seed_prunable_naming(&store, "doomed", &reference);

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

    // The stream lands now, its claim taken before the bytes reach the address; the collector
    // already probed (nothing referenced) and is paused before removing.
    let mut reader: &[u8] = text;
    let put = store.put_stream_owned(&mut reader).expect("stream lands");
    assert_eq!(put.digest(), sha256_digest(text));
    seam.release();
    let outcome = prune_rx
        .recv_timeout(Duration::from_secs(30))
        .expect("prune finishes")
        .expect("prune succeeds");
    drop(seam);

    assert_eq!(
        outcome.pruned_blobs, 0,
        "the stream's owner protects the digest from a probe taken before it landed: {outcome:?}"
    );
    assert!(store.blobs().exists(&sha256_digest(text)));
    assert_eq!(store.get_blob(&sha256_digest(text)).expect("bytes"), text);
    put.adopt();
    let _ = std::fs::remove_dir_all(&root);
}
