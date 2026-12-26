//! A retention pass whose blob probe already ran must still keep the text a pending
//! steering row committed while the collection was paused before removal.
//!
//! The child process seeds an old settled session whose event references the same
//! content-addressed digest as the steering text, starts a busy turn in another
//! session, then:
//!
//! 1. runs a real retention pass and stops it at `RETENTION_BEFORE_BLOB_REMOVE`
//!    (after the old event's delete committed and the reference probe missed the
//!    not-yet-committed pending row);
//! 2. submits steering with the same text, which puts the blob, commits the pending
//!    row and stops at `STEERING_AFTER_PENDING_SAVE` before the queue offer;
//! 3. releases only the retention seam so the collection has to decide whether the
//!    blob may be removed;
//! 4. is killed while the steering thread is still stopped before the offer.
//!
//! Reopening must find the text blob intact, recover the steering intent exactly
//! once, and leave one final receipt.

use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::mpsc;
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::Category;
use pet_kernel::failpoint;
use pet_kernel::ids::{DedupKey, Identity};
use pet_kernel::time::now_epoch_millis;
use pet_kernel::{AcceptOutcome, BlobRef};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_rpc::Backend;
use pet_store::{NewEvent, ReferencedBlob, Store, StoreOptions, PENDING_STEERING_DEFERRED};

const PROFILE: &str = "profile:steer-retention";
const INSTANCE: &str = "instance:steer-retention-child";
const SESSION: &str = "session:steer-retention";
const OLD_SESSION: &str = "session:old-shared-text";
const BRANCH: &str = "branch:main";
const STEER_TEXT: &str = "继续";
const STEER_SUBMISSION: &str = "submission:steer-retention-correction";
const PRIMARY_SUBMISSION: &str = "submission:steer-retention-primary";

const CHILD_FLAG: &str = "PET_STEER_RETENTION_CHILD";
const CHILD_ROOT: &str = "PET_STEER_RETENTION_ROOT";
const CHILD_MARKER: &str = "PET_STEER_RETENTION_MARKER";
const TEST_NAME: &str =
    "a_kill_after_retention_probe_and_pending_steering_keeps_the_text_for_recovery";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-steer-retention-{label}-{}-{}",
        std::process::id(),
        now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn old_event(identity: &Identity, name: &str, blob: Option<&BlobRef>) -> NewEvent {
    let mut payload = json!({
        "submissionId": "submission:old",
        "acceptanceReceiptRef": "receipt:old",
        "intentKind": "user_message",
        "sourceKind": "cli",
        "payloadDigest": "sha256:0000000000000000000000000000000000000000000000000000000000000000",
        "canonicalizationVersion": "g1-cjson-v1",
    });
    if let Some(blob) = blob {
        payload["outputRef"] = serde_json::to_value(blob).expect("blob ref");
    }
    NewEvent::new(
        format!("event:{name}"),
        Category::UserIntent,
        identity,
        payload,
    )
}

fn open_harness(root: &Path) -> Arc<Harness> {
    let workspace = root.join("workspace");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "test.sleep".to_string(),
            arguments: json!({"ms": 30_000}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("must not be reached before the kill"),
    ])));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.profile_id = PROFILE.to_string();
    config.instance_id = INSTANCE.to_string();
    config.instance_epoch = 1;
    config.backend_id = "backend:local-harness".to_string();
    config.test_tools = true;
    config.limits.retention_events = 1;
    config.limits.retention_seconds = 7 * 24 * 3600;
    Arc::new(
        Harness::open(config)
            .expect("harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(provider),
    )
}

fn submit(
    harness: &Harness,
    identity: &Identity,
    submission: &str,
    payload: &Value,
) -> Result<Option<String>, pet_rpc::RpcFault> {
    let receipt = harness.accept(identity, submission, payload, None)?;
    let receipt = match receipt {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => {
            return Err(pet_rpc::RpcFault::new(
                pet_rpc::RpcCode::InvalidParams,
                "unexpected acceptance conflict",
            ));
        }
    };
    harness.start_turn(identity, &receipt, submission, payload)
}

async fn run_child(root: PathBuf, marker: PathBuf) {
    let harness = open_harness(&root);
    let store = harness.store().clone();
    let base = harness.instance_identity();
    let old_identity = Identity::new(
        &base.profile_id,
        &base.instance_id,
        base.instance_epoch,
        &base.backend_id,
        OLD_SESSION,
        BRANCH,
    );
    let old_turn = old_identity.with_turn("turn:old");

    // Old settled session A whose event is the only event reference to the steering text.
    let old_blob = store
        .put_blob(STEER_TEXT.as_bytes())
        .expect("put old text blob");
    store
        .record_turn_start(&old_turn, "turn:old", Some("submission:old"))
        .expect("old turn start");
    let written = store
        .append_events(vec![
            old_event(&old_turn, "old-shared-text", Some(&old_blob)),
            old_event(&old_turn, "old-plain", None),
        ])
        .expect("append old turn");
    let through = written.last().expect("written").sequence;
    store
        .publish_through(OLD_SESSION, BRANCH, through)
        .expect("publish old turn");
    store
        .record_turn_terminal("turn:old", "completed", "event:terminal-old")
        .expect("settle old turn");

    // Active session B turn that will accept the steering correction.
    let mut identity = harness.instance_identity();
    identity.session_id = SESSION.to_string();
    identity.branch_id = BRANCH.to_string();
    let primary_payload = json!({"text": "run the long tool"});
    let turn = submit(&harness, &identity, PRIMARY_SUBMISSION, &primary_payload)
        .expect("primary submission starts")
        .expect("primary turn id");
    let deadline = Instant::now() + Duration::from_secs(20);
    while Instant::now() < deadline {
        let started = store
            .read_all_events(SESSION, BRANCH)
            .map(|events| {
                events.iter().any(|event| {
                    event.category == Category::OperationTransition
                        && event.payload["toState"] == json!("started")
                })
            })
            .unwrap_or(false);
        if started {
            break;
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }

    // 1. Real retention: delete the old event, probe the digest, pause before removal.
    let gc_seam = failpoint::arm(failpoint::RETENTION_BEFORE_BLOB_REMOVE);
    let (gc_tx, gc_rx) = mpsc::channel();
    {
        let store = store.clone();
        std::thread::spawn(move || {
            let _ = gc_tx.send(store.prune());
        });
    }
    assert!(
        gc_seam.wait_hit(Duration::from_secs(30)),
        "retention reached the blob removal seam"
    );

    // 2. Steering with the same text reuses the digest; the put and pending commit land
    //    while the collection is paused, and the thread stops before the queue offer.
    let steer_seam = failpoint::arm(pet_loop::recovery::STEERING_AFTER_PENDING_SAVE);
    let steer_harness = Arc::clone(&harness);
    let steer_identity = identity.clone();
    let steer_turn = turn.clone();
    let steering = std::thread::spawn(move || {
        submit(
            &steer_harness,
            &steer_identity,
            STEER_SUBMISSION,
            &json!({"turnId": steer_turn, "intentKind": "steering", "text": STEER_TEXT}),
        )
    });
    assert!(
        steer_seam.wait_hit(Duration::from_secs(30)),
        "the steering submission persisted its pending row before the offer"
    );

    // 3. Release only the retention seam; the collection has to honour the pending row.
    gc_seam.release();
    let outcome = gc_rx
        .recv_timeout(Duration::from_secs(30))
        .expect("retention pass finishes")
        .expect("retention pass succeeds");
    drop(gc_seam);
    assert!(
        outcome.pruned_rows >= 1,
        "retention removed the old event: {outcome:?}"
    );
    assert_eq!(
        outcome.pruned_blobs, 0,
        "the pending steering row keeps the shared digest: {outcome:?}"
    );
    assert!(
        store.blobs().exists(&old_blob.digest),
        "the steering text blob is still on disk: {outcome:?}"
    );

    // 4. The parent kills this process while the steering thread is still stopped at
    //    STEERING_AFTER_PENDING_SAVE and its queue offer has not run.
    std::fs::write(&marker, b"ready").expect("write ready marker");
    let _keep_alive = (steering, steer_seam);
    loop {
        std::thread::sleep(Duration::from_millis(50));
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_kill_after_retention_probe_and_pending_steering_keeps_the_text_for_recovery() {
    if std::env::var(CHILD_FLAG).is_ok() {
        let root = PathBuf::from(std::env::var(CHILD_ROOT).expect("child root"));
        let marker = PathBuf::from(std::env::var(CHILD_MARKER).expect("child marker"));
        run_child(root, marker).await;
        return;
    }

    let root = temp_root("kill-reopen");
    let marker = root.join("ready");
    let log_path = root.join("child.log");
    let log = std::fs::File::create(&log_path).expect("child log");
    let mut child = Command::new(std::env::current_exe().expect("test executable"))
        .arg("--exact")
        .arg(TEST_NAME)
        .arg("--test-threads=1")
        .env(CHILD_FLAG, "1")
        .env(CHILD_ROOT, &root)
        .env(CHILD_MARKER, &marker)
        .stdout(Stdio::null())
        .stderr(Stdio::from(log))
        .spawn()
        .expect("spawn child");

    let deadline = Instant::now() + Duration::from_secs(120);
    while Instant::now() < deadline {
        if marker.is_file() {
            break;
        }
        if let Some(status) = child.try_wait().expect("poll child") {
            let note = std::fs::read_to_string(&log_path).unwrap_or_default();
            panic!("child exited before the kill point ({status:?}):\n{note}");
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    assert!(
        marker.is_file(),
        "the child reached the kill point; log:\n{}",
        std::fs::read_to_string(&log_path).unwrap_or_default()
    );
    child.kill().expect("kill the stopped child");
    let status = child.wait().expect("reap child");
    assert!(
        !status.success(),
        "the probe must end in a kill: {status:?}"
    );

    let store = Store::open(StoreOptions::new(
        root.join("store"),
        PROFILE,
        "instance:restart",
        2,
    ))
    .expect("reopen the killed store");
    let identity = Identity::new(
        PROFILE,
        "instance:restart",
        store.instance_epoch(),
        "backend:local-harness",
        SESSION,
        BRANCH,
    );
    let outcome = pet_loop::recover(&store, &identity).expect("recover");
    assert_eq!(
        outcome.settled.len(),
        1,
        "exactly the interrupted primary turn is settled: {outcome:?}"
    );

    let events = store
        .read_all_events(SESSION, BRANCH)
        .expect("session events");
    let intents: Vec<_> = events
        .iter()
        .filter(|event| {
            event.category == Category::UserIntent
                && event.payload["submissionId"] == json!(STEER_SUBMISSION)
                && event.payload["intentKind"] == json!("steering")
        })
        .collect();
    assert_eq!(
        intents.len(),
        1,
        "the accepted steering text is recovered exactly once: {events:?}"
    );
    let intent = intents[0];
    let turn_id = intent
        .identity
        .turn_id
        .clone()
        .expect("the recovered intent belongs to its target turn");
    let digest = intent.payload["contentRef"]["digest"]
        .as_str()
        .expect("content digest");
    assert_eq!(
        digest,
        pet_kernel::canonical::sha256_digest(STEER_TEXT.as_bytes()),
        "the steering text reused the shared digest"
    );
    assert_eq!(
        store.get_blob(digest).expect("the blob exists"),
        STEER_TEXT.as_bytes(),
        "the recovered correction text is intact"
    );
    match store
        .read_referenced_blob(PROFILE, digest)
        .expect("the reference probe answers")
    {
        ReferencedBlob::Bytes(bytes) => assert_eq!(bytes, STEER_TEXT.as_bytes()),
        other => panic!("a recovered steering reference must keep its bytes: {other:?}"),
    }

    let receipts: Vec<_> = events
        .iter()
        .filter(|event| {
            event.category == Category::SteeringReceipt
                && event.payload["submissionId"] == json!(STEER_SUBMISSION)
        })
        .collect();
    let statuses: Vec<&str> = receipts
        .iter()
        .map(|event| event.payload["status"].as_str().expect("status"))
        .collect();
    assert_eq!(
        statuses,
        vec!["accepted", "deferred"],
        "one acceptance and one terminal receipt"
    );
    let receipt_ids: std::collections::BTreeSet<&str> = receipts
        .iter()
        .map(|event| event.event_id.as_str())
        .collect();
    assert_eq!(
        receipt_ids.len(),
        receipts.len(),
        "each receipt event is distinct"
    );
    let folded: Vec<_> = store
        .steering_receipts_for_turn(SESSION, BRANCH, &turn_id)
        .expect("fold receipts")
        .into_iter()
        .filter(|record| record.submission_id == STEER_SUBMISSION)
        .collect();
    assert_eq!(folded.len(), 1, "the submission has one final receipt");
    assert_eq!(folded[0].status, "deferred");

    let dedup = DedupKey::from_identity(&identity.with_turn(&turn_id), STEER_SUBMISSION);
    assert_eq!(
        store
            .pending_steering(&dedup)
            .expect("read pending")
            .expect("pending row")
            .state,
        PENDING_STEERING_DEFERRED
    );

    let before = events.len();
    let second = pet_loop::recover(&store, &identity).expect("second recovery");
    assert!(
        second.settled.is_empty(),
        "nothing is left open: {second:?}"
    );
    let after_events = store
        .read_all_events(SESSION, BRANCH)
        .expect("session events after second recovery");
    assert_eq!(
        after_events.len(),
        before,
        "a second recovery materializes nothing"
    );
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}
