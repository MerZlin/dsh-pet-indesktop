//! Live notifications from task settlement / acceptance match replay order.
//!
//! The loop holds the per-branch publication gate across its append→publish pair. Settling a
//! child or accepting a result while that pair is open must wait for the gate, publish through
//! the unified store branch publication entry, and hand the **whole** published batch to the
//! live notifier in sequence order. A direct `UPDATE published_at` publishes a higher row past
//! the loop's unpublished row (a visible hole) and never notifies the batch, so live consumers
//! miss rows that replay shows.

use std::path::{Path, PathBuf};
use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

use pet_harness::tasks::{ChildRunContext, ChildRunOutcome, ChildRunner, TaskConfig, TaskService};
use pet_kernel::event::{Category, EventEnvelope};
use pet_kernel::failpoint;
use pet_kernel::ports::BoxFut;
use pet_kernel::{CancelToken, Identity};
use pet_store::{NewEvent, Store, StoreOptions, TaskChildRow, TaskResultRow};
use serde_json::json;

struct NeverRunner;

impl ChildRunner for NeverRunner {
    fn run(&self, _ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        Box::pin(async { ChildRunOutcome::failed("this fixture spawns no child") })
    }
}

const SESSION: &str = "session:task-live";
const BRANCH: &str = "branch:main";
const TURN: &str = "turn:task-live";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-task-live-{label}-{}-{}",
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
        "profile:task-live",
        "instance:task-live",
        1,
    ))
    .expect("store opens")
}

fn identity() -> Identity {
    Identity::new(
        "profile:task-live",
        "instance:task-live",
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

fn recorder(store: &Store, root: &Path) -> Arc<Mutex<Vec<EventEnvelope>>> {
    let recorded = Arc::new(Mutex::new(Vec::new()));
    let tasks = TaskService::new(
        TaskConfig::new(1),
        Arc::new(NeverRunner),
        root.join("tasks"),
    )
    .with_store(store.clone());
    let sink = Arc::clone(&recorded);
    tasks.set_published_notifier(Arc::new(move |event: &EventEnvelope| {
        sink.lock().expect("recorded").push(event.clone());
    }));
    recorded
}

fn notify(recorded: &Arc<Mutex<Vec<EventEnvelope>>>, event: &EventEnvelope) {
    recorded.lock().expect("recorded").push(event.clone());
}

fn tail_matches(recorded: &Arc<Mutex<Vec<EventEnvelope>>>, store: &Store) {
    let live: Vec<String> = recorded
        .lock()
        .expect("recorded")
        .iter()
        .map(|event| event.event_id.clone())
        .collect();
    let canonical: Vec<String> = store
        .canonical_history(SESSION, BRANCH, 0)
        .expect("history")
        .events
        .into_iter()
        .map(|event| event.event_id)
        .collect();
    assert!(live.len() <= canonical.len(), "live cannot exceed replay");
    assert_eq!(
        live,
        canonical[canonical.len() - live.len()..].to_vec(),
        "live notifications must equal the replay tail"
    );
    let mut unique = live.clone();
    unique.sort();
    unique.dedup();
    assert_eq!(
        unique.len(),
        live.len(),
        "each event notified once: {live:?}"
    );
}

#[test]
fn settlement_and_acceptance_crossing_the_loop_publish_window_notify_like_replay() {
    let root = temp_root("cross");
    let store = open(&root);
    store
        .record_turn_start(&identity(), TURN, None)
        .expect("turn recorded");
    spawn_row(&store, "task:settle");
    spawn_row(&store, "task:accept");
    let recorded = recorder(&store, &root);

    // Phase 1: settlement crosses the loop's append->publish window.
    let seam = failpoint::arm(failpoint::EMIT_AFTER_APPEND);
    let loop_store = store.clone();
    let loop_recorded = Arc::clone(&recorded);
    let loop_thread = thread::spawn(move || {
        loop_store.with_branch_publish_lock(SESSION, BRANCH, |gate| {
            let written = gate.append_events(vec![loop_row("event:loop-settle")])?;
            failpoint::hit(failpoint::EMIT_AFTER_APPEND);
            let through = written
                .iter()
                .map(|event| event.sequence)
                .max()
                .unwrap_or(0);
            let published = gate.publish_through(SESSION, BRANCH, through)?;
            for event in &published {
                notify(&loop_recorded, event);
            }
            Ok(())
        })
    });
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "loop reached the append->publish window"
    );
    let settle_store = store.clone();
    let (settle_tx, settle_rx) = mpsc::channel();
    let settle_thread = thread::spawn(move || {
        let outcome = settle_store.task_settle_run(
            "task:settle",
            1,
            "settled",
            result_row("task:settle", 1, "settled across the loop window"),
            "2026-12-21T00:02:00.000Z",
        );
        let _ = settle_tx.send(outcome);
    });
    let early_settle = settle_rx.recv_timeout(Duration::from_millis(150));
    let early_settle_finished = early_settle.is_ok();
    seam.release();
    match early_settle {
        Ok(value) => value.expect("settlement succeeds"),
        Err(_) => settle_rx
            .recv_timeout(Duration::from_secs(10))
            .expect("settlement returns after release")
            .expect("settlement succeeds"),
    };
    loop_thread
        .join()
        .expect("loop joins")
        .expect("loop publishes");
    settle_thread.join().expect("settle joins");
    assert!(
        !early_settle_finished,
        "settlement must wait for the loop's append/publish pair"
    );
    tail_matches(&recorded, &store);
    drop(seam);

    // Phase 2: acceptance crosses the same window on the seeded result.
    recorded.lock().expect("recorded").clear();
    let seam = failpoint::arm(failpoint::EMIT_AFTER_APPEND);
    let loop_store = store.clone();
    let loop_recorded = Arc::clone(&recorded);
    let loop_thread = thread::spawn(move || {
        loop_store.with_branch_publish_lock(SESSION, BRANCH, |gate| {
            let written = gate.append_events(vec![loop_row("event:loop-accept")])?;
            failpoint::hit(failpoint::EMIT_AFTER_APPEND);
            let through = written
                .iter()
                .map(|event| event.sequence)
                .max()
                .unwrap_or(0);
            let published = gate.publish_through(SESSION, BRANCH, through)?;
            for event in &published {
                notify(&loop_recorded, event);
            }
            Ok(())
        })
    });
    assert!(
        seam.wait_hit(Duration::from_secs(10)),
        "loop reached the append->publish window again"
    );
    let accept_store = store.clone();
    let (accept_tx, accept_rx) = mpsc::channel();
    let accept_thread = thread::spawn(move || {
        let accepted = accept_store.task_accept_result_in_scope(
            SESSION,
            BRANCH,
            TURN,
            "task:settle",
            1,
            "2026-12-21T00:03:00.000Z",
        );
        let _ = accept_tx.send(accepted);
    });
    let early_accept = accept_rx.recv_timeout(Duration::from_millis(150));
    let early_accept_finished = early_accept.is_ok();
    seam.release();
    match early_accept {
        Ok(value) => value.expect("acceptance succeeds"),
        Err(_) => accept_rx
            .recv_timeout(Duration::from_secs(10))
            .expect("acceptance returns after release")
            .expect("acceptance succeeds"),
    };
    loop_thread
        .join()
        .expect("loop joins")
        .expect("loop publishes");
    accept_thread.join().expect("accept joins");
    assert!(
        !early_accept_finished,
        "acceptance must wait for the loop's append/publish pair"
    );
    tail_matches(&recorded, &store);
    drop(seam);

    // Phase 3: a task publish hands a foreign unpublished row to the same notifier.
    recorded.lock().expect("recorded").clear();
    store
        .append_events(vec![loop_row("event:foreign-durable")])
        .expect("foreign unpublished row is durable");
    spawn_row(&store, "task:batch");
    store
        .task_settle_run(
            "task:batch",
            1,
            "settled",
            result_row("task:batch", 1, "batch notification"),
            "2026-12-21T00:04:00.000Z",
        )
        .expect("settlement publishes the whole batch");
    let ids: Vec<String> = recorded
        .lock()
        .expect("recorded")
        .iter()
        .map(|event| event.event_id.clone())
        .collect();
    assert!(
        ids.contains(&"event:foreign-durable".to_string()),
        "the whole published batch is announced, including the foreign row: {ids:?}"
    );
    assert_eq!(
        ids.iter()
            .filter(|id| *id == "event:foreign-durable")
            .count(),
        1,
        "the foreign row is announced once: {ids:?}"
    );
    tail_matches(&recorded, &store);

    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_retry_republishes_a_durable_unpublished_result_lane_once_and_refuses_a_conflict() {
    let root = temp_root("retry-unpublished-lane");
    let store = open(&root);
    store
        .record_turn_start(&identity(), TURN, None)
        .expect("turn recorded");
    spawn_row(&store, "task:retry");
    let recorded = recorder(&store, &root);
    let row = result_row("task:retry", 1, "first durable result");
    assert!(store
        .task_record_result(row.clone())
        .expect("record result"));
    let lane = store
        .read_all_events(SESSION, BRANCH)
        .expect("events")
        .into_iter()
        .find(|event| event.payload["kind"] == json!("task_result"))
        .expect("result lane event");
    recorded.lock().expect("recorded").clear();

    let db = pet_store::schema::db_path(&root.join("store"));
    let connection = rusqlite::Connection::open(&db).expect("raw connection");
    assert_eq!(
        connection
            .execute(
                "UPDATE events SET published_at = NULL WHERE event_id = ?1",
                [&lane.event_id],
            )
            .expect("unpublish lane event"),
        1
    );
    drop(connection);

    assert!(
        !store
            .task_record_result(row.clone())
            .expect("retry of the same durable row"),
        "the duplicate stays a duplicate"
    );
    let retried = store
        .read_all_events(SESSION, BRANCH)
        .expect("events")
        .into_iter()
        .find(|event| event.event_id == lane.event_id)
        .expect("lane event");
    assert!(
        retried.watermark.published_at.is_some(),
        "the retry republishes the durable but unpublished lane event"
    );
    assert_eq!(
        recorded_ids_for(&recorded),
        vec![lane.event_id.clone()],
        "the republished batch is announced once"
    );

    recorded.lock().expect("recorded").clear();
    assert!(!store
        .task_record_result(row)
        .expect("an already published duplicate"));
    assert!(
        recorded_ids_for(&recorded).is_empty(),
        "a retry after publication announces nothing twice"
    );

    let conflict = store
        .task_record_result(result_row("task:retry", 1, "different result content"))
        .expect_err("a different row under the same key is a real conflict");
    assert!(
        format!("{conflict}").contains("different"),
        "the conflict names the disagreement: {conflict}"
    );
    let rows = store.task_results(TURN).expect("results");
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0].summary, "first durable result");
    drop(store);
    let _ = std::fs::remove_dir_all(&root);
}

fn recorded_ids_for(recorded: &Arc<Mutex<Vec<EventEnvelope>>>) -> Vec<String> {
    recorded
        .lock()
        .expect("recorded")
        .iter()
        .map(|event| event.event_id.clone())
        .collect()
}
