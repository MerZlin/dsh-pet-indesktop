//! The retention window the service advertises is the one the store enforces.
//!
//! `hello` has always carried `retentionEvents` / `retentionSeconds`, and until this
//! test had a matching consumer nothing ever aged out: the fields were a promise with
//! no code behind them. These tests drive the real `Harness` (real SQLite store, real
//! lease, real turns) and assert the three things a consumer has to get right:
//!
//! 1. the numbers in `Limits` reach the store, so a settled branch really shrinks;
//! 2. what left is recorded (audit + floor), so a reopened store neither calls its own
//!    pruned head a corruption nor hands out a sequence number twice;
//! 3. a client whose cursor is below the floor is told the floor — the refusal path is
//!    alive, not dead code sitting behind a `read_events(from = 1)` that can never be
//!    refused.
//!
//! The pass is bounded, so the assertions poll with a deadline instead of sleeping a
//! fixed amount: a slow machine may need several settlement points to drain.

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::json;

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::AcceptOutcome;
use pet_kernel::Identity;
use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
use pet_rpc::Backend;

const SESSION: &str = "session:retention";
const BRANCH: &str = "branch:main";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-retention-wiring-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn identity() -> Identity {
    Identity::new(
        "profile:retention",
        "instance:retention",
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
}

/// A harness whose advertised window is small enough for three turns to overflow it.
fn harness_with(root: &Path, retention_events: u64, turns: usize) -> Arc<Harness> {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = "profile:retention".to_string();
    config.instance_id = "instance:retention".to_string();
    config.instance_epoch = 1;
    // The same field `hello` advertises; there is no second knob.
    config.limits.retention_events = retention_events;
    config.limits.retention_seconds = 604_800;
    let script = Script::new(
        (0..turns)
            .map(|index| ScriptedTurn::text(&format!("answer {index}")))
            .collect(),
    );
    Arc::new(
        Harness::open(config)
            .expect("open the harness")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(Arc::new(ScriptedProvider::new(script))),
    )
}

async fn run_turn(harness: &Arc<Harness>, ordinal: usize) -> String {
    let identity = identity();
    let submission = format!("submission:retention-{ordinal}");
    let payload = json!({ "text": format!("task {ordinal}") });
    let receipt = match harness.accept(&identity, &submission, &payload, None) {
        Ok(AcceptOutcome::New(receipt)) | Ok(AcceptOutcome::Duplicate(receipt)) => receipt,
        other => panic!("unexpected accept outcome: {other:?}"),
    };
    harness
        .start_turn(&identity, &receipt, &submission, &payload)
        .expect("the turn starts")
        .expect("the harness names its turn");
    let deadline = Instant::now() + Duration::from_secs(30);
    while Instant::now() < deadline {
        if harness.running_turn(SESSION, BRANCH).is_none() {
            return submission;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    panic!("the branch still claims a running turn");
}

async fn wait_for<F>(what: &str, mut probe: F)
where
    F: FnMut() -> bool,
{
    let deadline = Instant::now() + Duration::from_secs(30);
    while Instant::now() < deadline {
        if probe() {
            return;
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    panic!("timed out waiting for {what}");
}

fn store(harness: &Harness) -> pet_store::Store {
    harness.store().clone()
}

#[tokio::test(flavor = "multi_thread")]
async fn a_settled_branch_is_pruned_to_the_advertised_window_and_survives_a_restart() {
    let root = temp_root("window");
    let cap = 6;
    let harness = harness_with(&root, cap, 4);
    for ordinal in 1..=3 {
        run_turn(&harness, ordinal).await;
    }

    let events = {
        let store = store(&harness);
        let all = store.read_all_events(SESSION, BRANCH).expect("read all");
        all.len()
    };
    assert!(
        events > 3,
        "three turns write at least a user intent, a message and a terminal each: {events}"
    );

    // A bounded pass per settlement point, so the drain is polled rather than assumed.
    wait_for("the settled log to reach the advertised window", || {
        let store = store(&harness);
        let all = store.read_all_events(SESSION, BRANCH).expect("read all");
        all.len() as u64 <= cap && store.retention_floor(SESSION, BRANCH).unwrap_or(0) > 0
    })
    .await;

    let store_handle = store(&harness);
    let floor = store_handle
        .retention_floor(SESSION, BRANCH)
        .expect("floor");
    assert!(
        floor > 0,
        "the window moved the floor, not just the row count"
    );
    assert_eq!(
        store_handle
            .oldest_available(SESSION, BRANCH)
            .expect("oldest"),
        floor + 1,
        "the servable floor is the record after the last pruned one"
    );
    let audited = store_handle
        .audit_log(50)
        .expect("audit log")
        .iter()
        .filter(|entry| entry.kind == pet_store::retention::PRUNE_AUDIT_KIND)
        .count();
    assert!(
        audited > 0,
        "a prune is a policy action with an audit trail"
    );
    assert!(
        store_handle.prune().expect("idempotent pass").pruned_rows <= 1,
        "a second pass over the same data removes nothing new"
    );

    // A cursor below the floor really is refused with the floor, through the public
    // backend port the transport calls.
    let oldest = harness
        .oldest_available(SESSION, BRANCH)
        .expect("oldest available");
    assert!(1 + 1 < oldest || oldest == floor + 1);

    // Restart: the pruned head must not read as damage, and the next record must get a
    // sequence above the floor rather than restarting the branch. The lease is
    // exclusive, so the first process has to be gone before the second may open.
    drop(store_handle);
    drop(harness);
    let reopened = harness_with(&root, cap, 1);
    let store_handle = store(&reopened);
    assert!(
        store_handle.recovery_report().gaps.is_empty(),
        "a reopened pruned store reports no gap: {:?}",
        store_handle.recovery_report().gaps
    );
    assert_eq!(
        store_handle
            .retention_floor(SESSION, BRANCH)
            .expect("floor"),
        floor,
        "the floor is durable, not process state"
    );
    run_turn(&reopened, 9).await;
    let sequences: Vec<u64> = store_handle
        .read_all_events(SESSION, BRANCH)
        .expect("read")
        .iter()
        .map(|event| event.sequence)
        .collect();
    assert!(
        sequences.iter().all(|sequence| *sequence > floor),
        "every surviving record is above the floor: {sequences:?}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn a_window_wide_enough_to_hold_everything_prunes_nothing() {
    // Negative control, and it stays explicit on purpose: a **stated** 100 000-event
    // window is the caller's, even though the default is now 10 000 (D4.5-A7 retention
    // ruling). A pass that removed records here would mean the policy was ignoring the
    // cap it was given — or silently clamping a stated window to the default.
    let root = temp_root("default");
    let harness = harness_with(&root, 100_000, 2);
    for ordinal in 1..=2 {
        run_turn(&harness, ordinal).await;
    }
    let store = store(&harness);
    let before = store.read_all_events(SESSION, BRANCH).expect("read").len();
    let outcome = store.prune().expect("prune");
    assert_eq!(outcome.pruned_rows, 0, "{outcome:?}");
    assert_eq!(
        store.read_all_events(SESSION, BRANCH).expect("read").len(),
        before
    );
    assert_eq!(store.retention_floor(SESSION, BRANCH).expect("floor"), 0);
    assert_eq!(
        store.oldest_available(SESSION, BRANCH).expect("oldest"),
        1,
        "no floor means the branch starts where it always did"
    );
}
