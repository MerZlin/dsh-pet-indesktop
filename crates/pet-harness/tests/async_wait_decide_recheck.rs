//! A wait decision's detail reads are revalidated against the branch visibility coordinate.
//!
//! The decision chooses a receipt and then reads the exact result row. A clear landing between
//! the decision and that detail read must not produce a stale receipt with no summary; the
//! wait re-reads the coordinate after `decide` and re-decides instead.

use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use pet_harness::async_inputs::AsyncInputs;
use pet_harness::tasks::{ChildRunContext, ChildRunOutcome, ChildRunner, TaskConfig, TaskService};
use pet_kernel::failpoint;
use pet_kernel::ports::{AsyncInputSource, AsyncWaitReadiness, AsyncWaitSelector, BoxFut};
use pet_kernel::{CancelToken, Identity};
use pet_store::{Store, StoreOptions, TaskChildRow, TaskResultRow};
use pet_tools::background::BackgroundProcesses;

struct NeverRunner;

impl ChildRunner for NeverRunner {
    fn run(&self, _ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async { ChildRunOutcome::failed("this fixture spawns no child") })
    }
}

const SESSION: &str = "session:recheck";
const BRANCH: &str = "branch:main";
const TURN: &str = "turn:parent";
const PROFILE: &str = "profile:recheck";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-wait-recheck-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("root");
    root
}

fn identity() -> Identity {
    Identity::new(
        PROFILE,
        "instance:recheck",
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn(TURN)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn clear_between_wait_decision_and_detail_read_redecides() {
    let root = temp_root("clear");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        PROFILE,
        "instance:recheck",
        1,
    ))
    .expect("store opens");
    let identity = identity();
    store
        .record_turn_start(&identity, TURN, None)
        .expect("turn recorded");
    store
        .task_record_spawn(TaskChildRow {
            task_id: "task:v3".to_string(),
            parent_turn_id: TURN.to_string(),
            parent_session_id: SESSION.to_string(),
            child_session_id: "session:child:v3".to_string(),
            workspace_mode: "read_only".to_string(),
            allowed_paths: Vec::new(),
            reserved_requests: 2,
            state: "running".to_string(),
            created_at: "2026-12-21T00:00:00.000Z".to_string(),
            updated_at: "2026-12-21T00:00:00.000Z".to_string(),
            role_id: None,
            role_name: None,
            role_kind: None,
            role_model_connection_id: None,
            role_model_id: None,
            model_provider: None,
            model_connection_id: None,
            model_id: None,
            model_protocol: None,
            config_revision: None,
            brief: None,
            exec_snapshot: None,
            detached: false,
            wall_clock_ms: None,
            tool_time_ms: None,
            origin: None,
        })
        .expect("child row");
    store
        .task_settle_run(
            "task:v3",
            1,
            "settled",
            TaskResultRow {
                task_id: "task:v3".to_string(),
                parent_turn_id: TURN.to_string(),
                result_revision: 1,
                kind: "committed".to_string(),
                summary: "VISIBLE-BEFORE-CLEAR".to_string(),
                result_ref: "task-result://task:v3/1".to_string(),
                artifact_refs: "[]".to_string(),
                verification_state: "unverified".to_string(),
                base_digest: String::new(),
                changed_paths: "[]".to_string(),
                requests_used: 1,
                recorded_at: "2026-12-21T00:01:00.000Z".to_string(),
                consumed_at: None,
                merge_committed_at: None,
                merge_claim_at: None,
            },
            "2026-12-21T00:02:00.000Z",
        )
        .expect("result settled and published");
    let tasks = TaskService::new(
        TaskConfig::new(1),
        Arc::new(NeverRunner),
        root.join("tasks"),
    )
    .with_store(store.clone());
    let inputs = Arc::new(AsyncInputs::new(
        store.clone(),
        tasks,
        Arc::new(BackgroundProcesses::new()),
    ));

    let seam = failpoint::arm("async.wait.decide_before_details");
    let waiter_inputs = Arc::clone(&inputs);
    let waiter_identity = identity.clone();
    let waiter = tokio::spawn(async move {
        waiter_inputs
            .wait(
                &waiter_identity,
                AsyncWaitSelector::Any,
                Duration::from_secs(10),
                CancelToken::new(),
            )
            .await
    });
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "the wait reached its decision before the detail read"
    );
    store
        .invalidate_history_memory(&identity, "clear")
        .expect("clear boundary lands after the decision");
    seam.release();
    let readiness = tokio::time::timeout(Duration::from_secs(10), waiter)
        .await
        .expect("the wait re-decides promptly")
        .expect("wait task joins");
    assert!(
        matches!(readiness, AsyncWaitReadiness::Idle),
        "a cleared result must not be returned as a stale receipt: {readiness:?}"
    );
    let _ = std::fs::remove_dir_all(&root);
}
