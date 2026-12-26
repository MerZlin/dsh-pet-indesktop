//! A recall digest read and a retention pass compete for the same blob through the
//! store's read/collect lease.
//!
//! Two orderings are pinned with the store's failpoint seams:
//!
//! * a valid scope reference pruned while the recall read holds its lease still reads
//!   complete, and the collection waits for the read;
//! * a scope reference pruned after the request but before its lease is granted is
//!   refused even when another scope still has a visible reference to the same digest,
//!   while that other scope remains able to read the shared blob.

use std::path::{Path, PathBuf};
use std::sync::mpsc;
use std::sync::Arc;
use std::time::Duration;

use serde_json::json;

use pet_harness::recall_source::StoreRecall;
use pet_kernel::event::{Category, ErrorClass, Outcome};
use pet_kernel::ports::{Tool, ToolContext};
use pet_kernel::{CancelToken, Identity};
use pet_store::{failpoint, NewEvent, RetentionPolicy, Store, StoreOptions};
use pet_tools::Recall;

const PROFILE: &str = "profile:recall-retention";
const INSTANCE: &str = "instance:recall-retention";
const SESSION: &str = "session:recall-retention";
const OTHER_SESSION: &str = "session:recall-retention-other";
const BRANCH: &str = "branch:main";

/// Holds the process-global failpoint registry for one test at a time.
async fn serial() -> tokio::sync::MutexGuard<'static, ()> {
    static LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());
    LOCK.lock().await
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-recall-retention-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("temp root");
    root
}

fn identity_in(session: &str, turn: &str) -> Identity {
    Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        session,
        BRANCH,
    )
    .with_turn(turn)
}

fn identity(turn: &str) -> Identity {
    identity_in(SESSION, turn)
}

fn plain_event(event_identity: &Identity, name: &str) -> NewEvent {
    NewEvent::new(
        format!("event:{name}"),
        Category::UserIntent,
        event_identity,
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

fn open_store(root: &Path) -> Store {
    let policy = RetentionPolicy::from_limits(1, 365 * 86_400).with_rows_per_pass(1_000);
    let mut options = StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1);
    options.retention = Some(policy);
    Store::open(options).expect("store opens")
}

fn seed(store: &Store) -> pet_kernel::BlobRef {
    let doomed = store
        .put_blob(b"recall bytes a pruned record was the only reference to")
        .expect("put doomed");
    let kept = store
        .put_blob(b"bytes the newest turn keeps")
        .expect("put kept");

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
    doomed
}

fn tool_context_in(session: &str) -> ToolContext {
    ToolContext {
        identity: identity_in(session, "turn:t2").with_operation("operation:recall"),
        workspace_root: std::env::temp_dir(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    }
}

async fn recall_digest_in(
    store: &Store,
    session: &str,
    digest: String,
) -> pet_kernel::ports::ToolExecution {
    let tool = Recall::new(StoreRecall::new(store.clone()).into_source());
    let ctx = tool_context_in(session);
    let arguments = json!({"digest": digest, "offset": 0, "maxBytes": 1024});
    let prepared = tool.prepare(&arguments, &ctx).expect("prepare");
    tool.execute(&prepared, ctx, CancelToken::new()).await
}

async fn recall_digest(store: &Store, digest: String) -> pet_kernel::ports::ToolExecution {
    recall_digest_in(store, SESSION, digest).await
}

fn wait_for_event_gone(store: &Store, event_id: &str) {
    let deadline = std::time::Instant::now() + Duration::from_secs(10);
    while store.event_by_id(event_id).expect("event lookup").is_some() {
        assert!(
            std::time::Instant::now() < deadline,
            "the retention pass did not delete {event_id} while the read held its lease"
        );
        std::thread::sleep(Duration::from_millis(10));
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_recall_digest_read_inside_its_window_wins_over_collection() {
    let _serial = serial().await;
    let root = temp_root("race");
    let store = open_store(&root);
    let doomed = seed(&store);
    let seam = Arc::new(failpoint::arm(failpoint::BLOB_READ_AFTER_REFERENCE_CHECK));

    let reader = {
        let store = store.clone();
        let digest = doomed.digest.clone();
        tokio::spawn(async move { recall_digest(&store, digest).await })
    };
    let waiter = Arc::clone(&seam);
    tokio::task::spawn_blocking(move || waiter.wait_hit(Duration::from_secs(30)))
        .await
        .expect("the waiter runs")
        .then_some(())
        .expect("recall's digest read reached the store's window");

    let (prune_tx, prune_rx) = mpsc::channel();
    {
        let store = store.clone();
        std::thread::spawn(move || {
            let _ = prune_tx.send(store.prune());
        });
    }
    wait_for_event_gone(&store, "event:with-doomed");
    let completed_early = prune_rx.recv_timeout(Duration::from_millis(200)).ok();
    let bytes_still_there = store.blobs().exists(&doomed.digest);

    seam.release();
    let execution = reader.await.expect("the reader task joins");
    assert!(
        completed_early.is_none(),
        "the pass completed while recall was inside its read window: {completed_early:?}"
    );
    let outcome = match completed_early {
        Some(outcome) => outcome,
        None => prune_rx
            .recv_timeout(Duration::from_secs(30))
            .expect("the pass finishes once the read is released"),
    }
    .expect("the pass itself succeeds");
    drop(seam);
    assert!(
        bytes_still_there,
        "the bytes were gone during the read window"
    );
    assert_eq!(
        execution.outcome,
        Outcome::Succeeded,
        "the read validated its scope reference under the lease and still reads it whole: {}",
        execution.summary
    );
    assert_eq!(
        execution.output.as_deref(),
        Some(&b"recall bytes a pruned record was the only reference to"[..])
    );
    assert_eq!(outcome.pruned_rows, 2, "{outcome:?}");
    assert_eq!(outcome.pruned_blobs, 1, "{outcome:?}");
    assert!(!store.blobs().exists(&doomed.digest));

    let after = recall_digest(&store, doomed.digest.clone()).await;
    assert_ne!(
        after.outcome,
        Outcome::Succeeded,
        "once the reference is gone, the digest is refused: {}",
        after.summary
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_pruned_scope_reference_is_refused_even_when_another_scope_shares_the_blob() {
    let _serial = serial().await;
    let root = temp_root("shared-scope-barrier");
    let store = open_store(&root);
    let shared = store
        .put_blob(b"shared bytes across two scopes")
        .expect("put shared");

    // Session A: the shared reference sits in the older turn, so the pass removes its rows.
    let a1 = identity_in(SESSION, "turn:a1");
    store
        .record_turn_start(&a1, "turn:a1", Some("submission:a1"))
        .expect("turn a1");
    let mut with_shared = plain_event(&a1, "a-shared");
    with_shared.payload["outputRef"] = serde_json::to_value(&shared).expect("ref");
    let written = store
        .append_events(vec![with_shared, plain_event(&a1, "a-plain")])
        .expect("append a1");
    store
        .publish_through(SESSION, BRANCH, written.last().unwrap().sequence)
        .expect("publish a1");
    store
        .record_turn_terminal("turn:a1", "completed", "event:terminal-a1")
        .expect("settle a1");
    let a2 = identity_in(SESSION, "turn:a2");
    store
        .record_turn_start(&a2, "turn:a2", Some("submission:a2"))
        .expect("turn a2");
    let written = store
        .append_events(vec![plain_event(&a2, "a-kept")])
        .expect("append a2");
    store
        .publish_through(SESSION, BRANCH, written[0].sequence)
        .expect("publish a2");
    store
        .record_turn_terminal("turn:a2", "completed", "event:terminal-a2")
        .expect("settle a2");

    // Session B: its newest record references the same digest and survives the pass.
    let b1 = identity_in(OTHER_SESSION, "turn:b1");
    store
        .record_turn_start(&b1, "turn:b1", Some("submission:b1"))
        .expect("turn b1");
    let mut b_shared = plain_event(&b1, "b-shared");
    b_shared.payload["outputRef"] = serde_json::to_value(&shared).expect("ref");
    let written = store.append_events(vec![b_shared]).expect("append b1");
    store
        .publish_through(OTHER_SESSION, BRANCH, written[0].sequence)
        .expect("publish b1");
    store
        .record_turn_terminal("turn:b1", "completed", "event:terminal-b1")
        .expect("settle b1");

    let before = recall_digest_in(&store, SESSION, shared.digest.clone()).await;
    assert_eq!(before.outcome, Outcome::Succeeded, "{}", before.summary);

    // Hold the collection after the row deletion committed and before it probes remaining
    // references: session A's scope reference is gone, session B's shared one remains.
    let seam = Arc::new(failpoint::arm(failpoint::RETENTION_BEFORE_BLOB_REMOVE));
    let (prune_tx, prune_rx) = mpsc::channel();
    {
        let store = store.clone();
        std::thread::spawn(move || {
            let _ = prune_tx.send(store.prune());
        });
    }
    let waiter = Arc::clone(&seam);
    tokio::task::spawn_blocking(move || waiter.wait_hit(Duration::from_secs(30)))
        .await
        .expect("the waiter runs")
        .then_some(())
        .expect("retention reached its collection barrier");
    wait_for_event_gone(&store, "event:a-shared");

    let pending = {
        let store = store.clone();
        let digest = shared.digest.clone();
        tokio::spawn(async move { recall_digest_in(&store, SESSION, digest).await })
    };
    tokio::time::sleep(Duration::from_millis(100)).await;
    assert!(
        !pending.is_finished(),
        "recall waits to acquire the lease the collection holds"
    );

    seam.release();
    let refused = pending.await.expect("the pending recall joins");
    let outcome = prune_rx
        .recv_timeout(Duration::from_secs(30))
        .expect("the pass finishes once the collection lease is released")
        .expect("the pass succeeds");
    drop(seam);

    assert_eq!(outcome.pruned_rows, 2, "{outcome:?}");
    assert_eq!(
        outcome.pruned_blobs, 0,
        "the other scope's visible shared reference keeps the blob: {outcome:?}"
    );
    assert!(store.blobs().exists(&shared.digest));
    assert_ne!(
        refused.outcome,
        Outcome::Succeeded,
        "scope A's reference was pruned before its lease, so A is refused: {}",
        refused.summary
    );
    assert_eq!(refused.error_class, Some(ErrorClass::NotFound));
    assert!(refused.output.is_none());

    let other = recall_digest_in(&store, OTHER_SESSION, shared.digest.clone()).await;
    assert_eq!(
        other.outcome,
        Outcome::Succeeded,
        "the other scope still reads its visible shared reference: {}",
        other.summary
    );
    assert_eq!(
        other.output.as_deref(),
        Some(&b"shared bytes across two scopes"[..])
    );

    let _ = std::fs::remove_dir_all(&root);
}

/// A direct `digest` page whose `maxBytes` cannot fit the next UTF-8 character must refuse
/// explicitly instead of succeeding with 0 bytes and a continuation at the same offset.
#[tokio::test]
async fn direct_digest_page_too_small_for_one_utf8_character_is_invalid_input() {
    // Holds `serial()` because blob reads pass through process-global failpoints that the
    // two retention-race tests above arm and release under this lock.
    let _serial = serial().await;
    let root = temp_root("utf8-too-small");
    let store = open_store(&root);
    let blob = store.put_blob("界".as_bytes()).expect("put utf8 blob");
    let who = identity("turn:p22").with_operation("operation:p22-source");
    let mut result_event = NewEvent::new(
        "event:p22-result",
        Category::ToolResult,
        &who,
        json!({
            "operationId": "operation:p22-source",
            "outcome": "succeeded",
            "pairState": "paired",
            "summary": "utf8 output",
        }),
    );
    result_event.payload["outputRef"] = serde_json::to_value(&blob).expect("blob ref");
    result_event.payload["outputDigest"] = json!(blob.digest);
    store
        .append_events(vec![plain_event(&who, "p22-user"), result_event])
        .expect("append reference");
    store
        .publish_through(SESSION, BRANCH, 2)
        .expect("publish reference");

    let tool = Recall::new(StoreRecall::new(store.clone()).into_source());
    let ctx = ToolContext {
        identity: who.with_operation("operation:p22-caller"),
        workspace_root: root.clone(),
        permission_revision: 1,
        non_interactive: true,
        outside_workspace: false,
    };
    let arguments = json!({"digest": blob.digest, "offset": 0, "maxBytes": 1});
    let prepared = tool.prepare(&arguments, &ctx).expect("prepare");
    let refused = tool
        .execute(&prepared, ctx.clone(), CancelToken::new())
        .await;
    assert_eq!(refused.outcome, Outcome::NotStarted, "{}", refused.summary);
    assert_eq!(refused.error_class, Some(ErrorClass::InvalidInput));
    assert!(
        refused.summary.contains("maxBytes"),
        "refusal must name maxBytes: {}",
        refused.summary
    );

    let fit_arguments = json!({"digest": blob.digest, "offset": 0, "maxBytes": 3});
    let prepared = tool.prepare(&fit_arguments, &ctx).expect("prepare fit");
    let fit = tool.execute(&prepared, ctx, CancelToken::new()).await;
    assert_eq!(fit.outcome, Outcome::Succeeded, "{}", fit.summary);
    assert_eq!(fit.output.as_deref(), Some("界".as_bytes()));
    assert_eq!(fit.details.as_ref().unwrap()["eof"], json!(true));

    let _ = std::fs::remove_dir_all(&root);
}
