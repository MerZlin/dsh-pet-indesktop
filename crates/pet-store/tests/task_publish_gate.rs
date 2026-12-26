//! Task result / acceptance publication goes through the branch publication gate.
//!
//! The loop holds that gate across its append→publish pair. A settlement or an acceptance that
//! publishes its own row with a direct `UPDATE events SET published_at` can slip inside that
//! window: its row becomes visible while the loop's lower-sequence row is still invisible (a
//! visible hole), and the loop's later publish never returns the already-published row. These
//! tests stop the loop at `EMIT_AFTER_APPEND`, cross it with a real settlement / acceptance,
//! and assert that the task write waits for the pair and that replay has no hole.

use std::path::{Path, PathBuf};
use std::sync::mpsc;
use std::sync::Mutex;
use std::thread;
use std::time::Duration;

use pet_kernel::event::Category;
use pet_kernel::failpoint;
use pet_kernel::ids::Identity;
use pet_store::tasks::{result_receipt, SettleOutcome};
use pet_store::{NewEvent, Store, StoreOptions, TaskChildRow, TaskResultRow};
use serde_json::json;

const SESSION: &str = "session:publish-gate";
const BRANCH: &str = "branch:main";
const TURN: &str = "turn:publish-gate";

static SEAM_LOCK: Mutex<()> = Mutex::new(());

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-task-publish-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("root");
    root
}

fn open(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root.join("store"),
        "profile:publish",
        "instance:publish",
        1,
    ))
    .expect("store opens")
}

fn identity() -> Identity {
    Identity::new(
        "profile:publish",
        "instance:publish",
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn(TURN)
}

fn spawn_row(store: &Store, task_id: &str) {
    store
        .task_record_spawn(TaskChildRow {
            task_id: task_id.to_string(),
            parent_turn_id: TURN.to_string(),
            parent_session_id: SESSION.to_string(),
            child_session_id: format!("session:child:{task_id}"),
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
        .expect("spawn row");
}

fn result_row(task_id: &str, revision: u64, summary: &str) -> TaskResultRow {
    TaskResultRow {
        task_id: task_id.to_string(),
        parent_turn_id: TURN.to_string(),
        result_revision: revision,
        kind: "committed".to_string(),
        summary: summary.to_string(),
        result_ref: format!("task-result://{task_id}/{revision}"),
        artifact_refs: "[]".to_string(),
        verification_state: "unverified".to_string(),
        base_digest: String::new(),
        changed_paths: "[]".to_string(),
        requests_used: 1,
        recorded_at: "2026-12-21T00:01:00.000Z".to_string(),
        consumed_at: None,
        merge_committed_at: None,
        merge_claim_at: None,
    }
}

fn loop_row(event_id: &str) -> NewEvent {
    NewEvent::new(
        event_id,
        Category::Branch,
        &identity(),
        json!({
            "kind": "background_started",
            "taskId": "bg-loop",
            "revision": 1,
            "program": "probe",
        }),
    )
}

fn visible_sequences(store: &Store) -> Vec<u64> {
    store
        .read_visible_events(SESSION, BRANCH, 0, 100)
        .expect("visible events")
        .into_iter()
        .map(|event| event.sequence)
        .collect()
}

#[test]
fn settle_waits_for_the_loop_append_publish_pair_and_leaves_no_visible_hole() {
    let _seam_guard = SEAM_LOCK
        .lock()
        .unwrap_or_else(|poison| poison.into_inner());
    let root = temp_root("settle");
    let store = open(&root);
    store
        .record_turn_start(&identity(), TURN, None)
        .expect("turn recorded");
    spawn_row(&store, "task:settle");
    let seam = failpoint::arm(failpoint::EMIT_AFTER_APPEND);

    let loop_store = store.clone();
    let loop_thread = thread::spawn(move || {
        loop_store.with_branch_publish_lock(SESSION, BRANCH, |gate| {
            let written = gate.append_events(vec![loop_row("event:loop-settle")])?;
            failpoint::hit(failpoint::EMIT_AFTER_APPEND);
            let through = written
                .iter()
                .map(|event| event.sequence)
                .max()
                .unwrap_or(0);
            gate.publish_through(SESSION, BRANCH, through)?;
            Ok(())
        })
    });
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "loop reached the append->publish window"
    );

    let settle_store = store.clone();
    let (tx, rx) = mpsc::channel();
    let settle_thread = thread::spawn(move || {
        let outcome = settle_store.task_settle_run(
            "task:settle",
            1,
            "settled",
            result_row("task:settle", 1, "settled across the seam"),
            "2026-12-21T00:02:00.000Z",
        );
        let _ = tx.send(outcome);
    });

    let early = rx.recv_timeout(Duration::from_millis(150));
    let early_finished = early.is_ok();
    let during = visible_sequences(&store);
    seam.release();
    let outcome = match early {
        Ok(value) => value.expect("settlement succeeds"),
        Err(_) => rx
            .recv_timeout(Duration::from_secs(10))
            .expect("settlement finishes after the loop publishes")
            .expect("settlement succeeds"),
    };
    loop_thread
        .join()
        .expect("loop joins")
        .expect("loop publishes");
    settle_thread.join().expect("settle joins");

    assert!(
        !early_finished,
        "a settlement must wait for the loop's append/publish pair instead of publishing inside it"
    );
    assert!(
        during.is_empty(),
        "no row may become visible while the loop's lower row is unpublished: {during:?}"
    );
    assert_eq!(outcome, SettleOutcome::Written);
    let final_visible = visible_sequences(&store);
    assert_eq!(
        final_visible,
        vec![1, 2],
        "replay exposes the loop row and the task result contiguously"
    );
    let history = store
        .canonical_history(SESSION, BRANCH, 0)
        .expect("history");
    assert_eq!(
        history
            .events
            .iter()
            .map(|event| event.sequence)
            .collect::<Vec<_>>(),
        vec![1, 2]
    );
    let result_event = history
        .events
        .iter()
        .find(|event| event.payload["kind"] == json!("task_result"))
        .expect("task_result event is visible");
    assert!(result_event.watermark.published_at.is_some());
    let _ = result_receipt("task:settle", 1);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn acceptance_waits_for_the_loop_append_publish_pair_and_preserves_lineage_order() {
    let _seam_guard = SEAM_LOCK
        .lock()
        .unwrap_or_else(|poison| poison.into_inner());
    let root = temp_root("accept");
    let store = open(&root);
    store
        .record_turn_start(&identity(), TURN, None)
        .expect("turn recorded");
    spawn_row(&store, "task:accept");
    store
        .task_settle_run(
            "task:accept",
            1,
            "settled",
            result_row("task:accept", 1, "result awaiting acceptance"),
            "2026-12-21T00:02:00.000Z",
        )
        .expect("seed result");
    let seeded = visible_sequences(&store);
    assert_eq!(
        seeded,
        vec![1],
        "the fixture needs one published result event"
    );
    let seam = failpoint::arm(failpoint::EMIT_AFTER_APPEND);

    let loop_store = store.clone();
    let loop_thread = thread::spawn(move || {
        loop_store.with_branch_publish_lock(SESSION, BRANCH, |gate| {
            let written = gate.append_events(vec![loop_row("event:loop-accept")])?;
            failpoint::hit(failpoint::EMIT_AFTER_APPEND);
            let through = written
                .iter()
                .map(|event| event.sequence)
                .max()
                .unwrap_or(0);
            gate.publish_through(SESSION, BRANCH, through)?;
            Ok(())
        })
    });
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "loop reached the append->publish window"
    );

    let accept_store = store.clone();
    let (tx, rx) = mpsc::channel();
    let accept_thread = thread::spawn(move || {
        let accepted = accept_store.task_accept_result_in_scope(
            SESSION,
            BRANCH,
            TURN,
            "task:accept",
            1,
            "2026-12-21T00:03:00.000Z",
        );
        let _ = tx.send(accepted);
    });

    let early = rx.recv_timeout(Duration::from_millis(150));
    let early_finished = early.is_ok();
    let during = visible_sequences(&store);
    seam.release();
    let accepted = match early {
        Ok(value) => value.expect("acceptance succeeds"),
        Err(_) => rx
            .recv_timeout(Duration::from_secs(10))
            .expect("acceptance finishes after the loop publishes")
            .expect("acceptance succeeds"),
    };
    loop_thread
        .join()
        .expect("loop joins")
        .expect("loop publishes");
    accept_thread.join().expect("accept joins");

    assert!(
        !early_finished,
        "an acceptance must wait for the loop's append/publish pair"
    );
    assert!(
        during == vec![1],
        "acceptance must not make a higher row visible past an unpublished loop row: {during:?}"
    );
    assert!(accepted, "the acceptance event is published");
    let final_visible = visible_sequences(&store);
    assert_eq!(
        final_visible,
        vec![1, 2, 3],
        "loop row, original result row and acceptance row are contiguous in replay"
    );
    let history = store
        .canonical_history(SESSION, BRANCH, 0)
        .expect("history");
    let kinds: Vec<&str> = history
        .events
        .iter()
        .filter_map(|event| event.payload["kind"].as_str())
        .collect();
    assert_eq!(
        kinds,
        vec!["task_result", "background_started", "task_result_accepted"]
    );
    let _ = std::fs::remove_dir_all(&root);
}
