//! A retention pass killed between its commit and its blob collection.
//!
//! A pass has two halves that cannot be one transaction: the delete, the floor and
//! the audit row commit together (a store whose head is gone with no floor to
//! explain it is, correctly, read as mid-log corruption), and only then may the
//! blob files those records named be removed. Between the two there is a window in
//! which the log is already pruned and the bytes are all still on disk.
//!
//! What a crash in that window must not do:
//!
//! * lose a blob a surviving record still references — collection happens after
//!   the commit, so nothing referenced can be inside the window;
//! * leave the log unreadable — the floor committed with the delete, so the next
//!   open sees a pruned head, not a damaged one;
//! * lose or reuse a sequence number, or leave the audit trail pointing at a
//!   deletion the store cannot explain.
//!
//! What it does leave behind is bytes: digests whose last reference went in the
//! committed delete are retained, because the digests themselves were only named by
//! the rows that are gone. Retention is not a ledger of pending work, so the
//! continuation is "remove the file again when something names it", which is what
//! [`pet_store::BlobStore::remove`] is for: it answers `false` for bytes that are
//! already gone instead of failing. The residual is disk, bounded by one pass's
//! deleted rows, and this file states it rather than hiding it.
//!
//! The probe is honest about its own shape: the child process is stopped at a
//! registered seam and then killed by its parent (`TerminateProcess` on Windows,
//! `SIGKILL` on Unix). That is an abrupt process exit — not power loss, and not a
//! statement about unflushed page cache.

use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use pet_kernel::event::Category;
use pet_kernel::ids::Identity;
use pet_kernel::time::now_epoch_millis;
use pet_store::{failpoint, schema, NewEvent, RetentionPolicy, Store, StoreOptions};
use serde_json::json;

const SESSION: &str = "session:s1";
const BRANCH: &str = "branch:b1";
const CHILD_FLAG: &str = "PET_STORE_CRASH_CHILD";
const CHILD_ROOT: &str = "PET_STORE_CRASH_ROOT";
const CHILD_MARKER: &str = "PET_STORE_CRASH_MARKER";
const CHILD_SEAM: &str = "PET_STORE_CRASH_SEAM";
/// The test the child process re-runs; `--exact` needs the real name.
const TEST_NAME: &str = "a_kill_between_the_commit_and_the_blob_collection_keeps_the_log_whole";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-retention-crash-{label}-{}-{}",
        std::process::id(),
        now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("create temp root");
    root
}

fn policy() -> RetentionPolicy {
    // One surviving record per branch: the two records of the first turn are the
    // overflow, so a single pass deletes exactly them.
    RetentionPolicy::from_limits(1, 365 * 86_400).with_rows_per_pass(1_000)
}

fn open_with(root: &Path) -> Store {
    let mut options = StoreOptions::new(root, "profile:test", "instance:writer", 1);
    options.retention = Some(policy());
    Store::open(options).expect("store opens")
}

fn identity(turn: &str) -> Identity {
    Identity::new(
        "profile:test",
        "instance:writer",
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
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

/// Seeds the shape every assertion below is stated against:
///
/// * sequences 1 and 2 belong to a settled turn; sequence 1 carries `doomed`;
/// * sequence 3 belongs to the newest settled turn and carries `kept`;
/// * the window is one record, so a pass deletes sequences 1-2 and, with nothing
///   else referencing it, would then collect `doomed` — the digest the kill probe
///   has to keep on disk.
fn seed(root: &Path) -> (pet_kernel::BlobRef, pet_kernel::BlobRef) {
    let store = open_with(root);
    let doomed = store
        .put_blob(b"bytes only a pruned record referenced")
        .expect("put");
    let kept = store
        .put_blob(b"bytes a surviving record references")
        .expect("put");

    let first = identity("turn:t1");
    store
        .record_turn_start(&first, "turn:t1", Some("submission:s1"))
        .expect("turn start");
    let mut with_doomed = plain_event(&first, "with-doomed");
    with_doomed.payload["outputRef"] = serde_json::to_value(&doomed).expect("ref");
    store
        .append_events(vec![with_doomed, plain_event(&first, "plain")])
        .expect("append first");
    store
        .publish_through(SESSION, BRANCH, 2)
        .expect("publish first");
    store
        .record_turn_terminal("turn:t1", "completed", "event:terminal")
        .expect("settle first");

    let second = identity("turn:t2");
    store
        .record_turn_start(&second, "turn:t2", Some("submission:s2"))
        .expect("turn start");
    let mut with_kept = plain_event(&second, "with-kept");
    with_kept.payload["outputRef"] = serde_json::to_value(&kept).expect("ref");
    store.append_events(vec![with_kept]).expect("append second");
    store
        .publish_through(SESSION, BRANCH, 3)
        .expect("publish second");
    store
        .record_turn_terminal("turn:t2", "completed", "event:terminal2")
        .expect("settle second");
    (doomed, kept)
}

/// Every digest one event's payload points at, by the same rule the store uses.
fn referenced_digests(event: &pet_kernel::event::EventEnvelope) -> Vec<String> {
    fn walk(value: &serde_json::Value, out: &mut Vec<String>) {
        match value {
            serde_json::Value::Object(map) => {
                if let (Some(digest), Some(blob_id)) = (
                    map.get("digest").and_then(|v| v.as_str()),
                    map.get("blobId").and_then(|v| v.as_str()),
                ) {
                    if blob_id.strip_prefix("blob:") == Some(digest) {
                        out.push(digest.to_string());
                    }
                }
                for child in map.values() {
                    walk(child, out);
                }
            }
            serde_json::Value::Array(items) => {
                for item in items {
                    walk(item, out);
                }
            }
            _ => {}
        }
    }
    let mut out = Vec::new();
    walk(&event.payload, &mut out);
    out
}

/// The child: opens the store, runs one pass, and stops at the seam it was given
/// so its parent can kill it there.
fn run_child() -> ! {
    let root = PathBuf::from(std::env::var(CHILD_ROOT).expect("child root"));
    let marker = PathBuf::from(std::env::var(CHILD_MARKER).expect("child marker"));
    let seam_name = std::env::var(CHILD_SEAM)
        .unwrap_or_else(|_| failpoint::RETENTION_AFTER_COMMIT_BEFORE_BLOB_GC.to_string());
    let seam = failpoint::arm(&seam_name);
    let store = open_with(&root);
    let passer = store.clone();
    std::thread::spawn(move || {
        let _ = passer.prune();
    });
    if !seam.wait_hit(Duration::from_secs(60)) {
        // Nothing reached the seam: the parent must see a failure, not a timeout.
        std::fs::write(&marker, b"missed").expect("write marker");
        std::process::exit(4);
    }
    std::fs::write(&marker, seam_name.as_bytes()).expect("write marker");
    // The parent kills this process; the loop is only here so nothing else runs.
    loop {
        std::thread::sleep(Duration::from_millis(50));
    }
}

#[test]
fn a_kill_between_the_commit_and_the_blob_collection_keeps_the_log_whole() {
    if std::env::var(CHILD_FLAG).is_ok() {
        run_child();
    }
    kill_at(
        failpoint::RETENTION_AFTER_COMMIT_BEFORE_BLOB_GC,
        "after-commit",
    );
}

#[test]
fn a_kill_after_the_collection_claimed_a_digest_keeps_the_log_whole() {
    if std::env::var(CHILD_FLAG).is_ok() {
        run_child();
    }
    kill_at(failpoint::RETENTION_BEFORE_BLOB_REMOVE, "before-remove");
}

fn kill_at(seam: &str, label: &str) {
    let root = temp_root(label);
    let (doomed, kept) = seed(&root);

    // The child needs the lease, so the seeding process has to be gone first.
    let marker = root.join("crash-marker");
    let mut child = Command::new(std::env::current_exe().expect("test executable"))
        .arg("--exact")
        .arg(TEST_NAME)
        .arg("--test-threads=1")
        .env(CHILD_FLAG, "1")
        .env(CHILD_ROOT, &root)
        .env(CHILD_MARKER, &marker)
        .env(CHILD_SEAM, seam)
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .expect("spawn the crash child");

    let deadline = Instant::now() + Duration::from_secs(120);
    while Instant::now() < deadline {
        if marker.is_file() {
            break;
        }
        if let Some(status) = child.try_wait().expect("poll the child") {
            let note = std::fs::read_to_string(&marker).unwrap_or_default();
            panic!("the child left before reaching the seam ({status:?}), marker: {note:?}");
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    let reached = std::fs::read_to_string(&marker).unwrap_or_default();
    assert_eq!(
        reached, seam,
        "the child stopped at the expected seam; it reported {reached:?}"
    );
    // Abrupt termination: the process never unwinds, never flushes, never returns.
    child.kill().expect("kill the stopped child");
    let status = child.wait().expect("reap the child");
    assert!(
        !status.success(),
        "the probe has to end in a kill, not a clean exit: {status:?}"
    );

    // -- what the restart must find -----------------------------------
    let store = open_with(&root);
    assert!(
        store.recovery_report().gaps.is_empty(),
        "a pruned head with a committed floor is not a gap: {:?}",
        store.recovery_report().gaps
    );
    assert_eq!(
        store.retention_floor(SESSION, BRANCH).expect("floor"),
        2,
        "the delete committed with its floor before the kill"
    );
    assert_eq!(
        store.oldest_available(SESSION, BRANCH).expect("oldest"),
        3,
        "the servable floor is the record after the last pruned one"
    );
    let remaining: Vec<u64> = store
        .read_all_events(SESSION, BRANCH)
        .expect("read all")
        .iter()
        .map(|event| event.sequence)
        .collect();
    assert_eq!(
        remaining,
        vec![3],
        "the pass removed sequences 1-2 and no more"
    );

    // Every surviving reference still has its bytes.
    let kept_bytes = store
        .get_blob(&kept.digest)
        .expect("a surviving reference keeps its bytes");
    assert_eq!(kept_bytes, b"bytes a surviving record references");
    for event in store.read_all_events(SESSION, BRANCH).expect("read all") {
        for digest in referenced_digests(&event) {
            assert!(
                store.blobs().exists(&digest),
                "sequence {} still references {digest} and the bytes must be there",
                event.sequence
            );
        }
    }

    // The bytes the committed delete orphaned are retained, and the read path says
    // so precisely: not referenced (a refusal), never a storage fault.
    assert!(
        store.blobs().exists(&doomed.digest),
        "collection had not run when the process died, so the bytes are still here"
    );
    match store
        .read_referenced_blob("profile:test", &doomed.digest)
        .expect("the probe answers")
    {
        pet_store::ReferencedBlob::Unreferenced => {}
        other => panic!("an orphan is unreferenced, not a fault: {other:?}"),
    }
    // The floor row and the audit row it names agree with each other and with the
    // rows that are gone: a restart reads one deletion, explained once.
    let connection = rusqlite::Connection::open_with_flags(
        schema::db_path(&root),
        rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
    )
    .expect("read the store file");
    let (floor, rows, audit_id): (i64, i64, Option<i64>) = connection
        .query_row(
            "SELECT floor_sequence, pruned_rows, audit_id FROM retention_floors \
             WHERE session_id = ?1 AND branch_id = ?2",
            rusqlite::params![SESSION, BRANCH],
            |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
        )
        .expect("the floor row");
    assert_eq!((floor, rows), (2, 2), "the floor names what left");
    let audit_id = audit_id.expect("a pruned floor names its audit row");
    let (kind, detail): (String, String) = connection
        .query_row(
            "SELECT kind, detail FROM recovery_audit WHERE audit_id = ?1",
            [audit_id],
            |row| Ok((row.get(0)?, row.get(1)?)),
        )
        .expect("the audit row the floor names");
    assert_eq!(kind, pet_store::retention::PRUNE_AUDIT_KIND);
    let detail: serde_json::Value = serde_json::from_str(&detail).expect("audit detail");
    assert_eq!(detail["floorSequence"], 2, "{detail}");
    assert_eq!(detail["prunedRows"], 2, "{detail}");
    drop(connection);

    // The continuation after the kill has nothing left to undo: the rows the pass
    // removed are gone from the log and its floor already explains them, so a pass
    // over the same data is a no-op.
    let second_pass = store.prune().expect("a pass after the restart");
    assert_eq!(
        second_pass.pruned_rows, 0,
        "nothing the killed pass removed is still owed: {second_pass:?}"
    );

    // Sequence numbers keep moving above the floor: the killed pass consumed 1 and 2,
    // and the next record is 3 — not a restart at 1 over a floor that says otherwise.
    let next = identity("turn:t3");
    store
        .record_turn_start(&next, "turn:t3", Some("submission:s3"))
        .expect("turn start");
    let mut fresh = plain_event(&next, "after-restart");
    fresh.payload["outputRef"] = serde_json::to_value(&kept).expect("ref");
    store
        .append_events(vec![fresh])
        .expect("append after restart");
    store
        .publish_through(SESSION, BRANCH, 4)
        .expect("publish after restart");
    let sequences: Vec<u64> = store
        .read_all_events(SESSION, BRANCH)
        .expect("read all")
        .iter()
        .map(|event| event.sequence)
        .collect();
    assert_eq!(
        sequences,
        vec![3, 4],
        "the sequence after the floor is handed out once, never reused"
    );
    store
        .record_turn_terminal("turn:t3", "completed", "event:terminal3")
        .expect("settle");

    // Collecting the orphan now is exactly "run the removal again": the first call
    // removes the bytes, the second says they were already gone. Nothing else has
    // to be repaired for the pass to be finished.
    assert!(
        store.blobs().remove(&doomed.digest).expect("remove"),
        "the retained orphan is removable by a plain repeat"
    );
    assert!(
        !store.blobs().remove(&doomed.digest).expect("remove again"),
        "collection is idempotent: already gone is not an error"
    );
    assert!(
        store.blobs().exists(&kept.digest),
        "a digest a surviving record references is untouched by either call"
    );
}
