//! Task result and result-acceptance lane events name the instance writing them now.
//!
//! Reopening a store grants a new epoch. A settlement or acceptance written after the restart
//! must not inherit the previous epoch from the branch's last historical envelope.

use std::path::{Path, PathBuf};

use pet_kernel::event::Category;
use pet_kernel::Identity;
use pet_store::{NewEvent, Store, StoreOptions, TaskChildRow, TaskResultRow};
use serde_json::json;

const PROFILE: &str = "profile:lane-epoch";
const SESSION: &str = "session:lane";
const BRANCH: &str = "branch:main";
const TURN: &str = "turn:lane";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-task-lane-epoch-{label}-{}-{}",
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
        PROFILE,
        "instance:lane",
        1,
    ))
    .expect("store opens")
}

fn identity(epoch: u64) -> Identity {
    Identity::new(
        PROFILE,
        &format!("instance:{epoch}"),
        epoch,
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

fn result_row(task_id: &str) -> TaskResultRow {
    TaskResultRow {
        task_id: task_id.to_string(),
        parent_turn_id: TURN.to_string(),
        result_revision: 1,
        kind: "committed".to_string(),
        summary: "after restart".to_string(),
        result_ref: format!("task-result://{task_id}/1"),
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

#[test]
fn task_result_and_acceptance_lanes_use_the_current_instance_after_reopen() {
    let root = temp_root("reopen");
    {
        let store = open(&root);
        assert_eq!(store.instance_epoch(), 1);
        let first = identity(1);
        store
            .record_turn_start(&first, TURN, None)
            .expect("turn recorded");
        let written = store
            .append_events(vec![NewEvent::new(
                "event:before-restart",
                Category::Branch,
                &first,
                json!({
                    "kind": "background_started",
                    "taskId": "bg-before-restart",
                    "revision": 1,
                    "program": "seed",
                }),
            )])
            .expect("branch event");
        let sequence = written[0].sequence;
        store
            .publish_through(SESSION, BRANCH, sequence)
            .expect("branch event published");
        spawn_row(&store, "task:lane");
    }

    let store = open(&root);
    assert_eq!(
        store.instance_epoch(),
        2,
        "reopening the store grants a new epoch"
    );
    let outcome = store
        .task_settle_run(
            "task:lane",
            1,
            "settled",
            result_row("task:lane"),
            "2026-12-21T00:02:00.000Z",
        )
        .expect("settlement");
    assert_eq!(outcome, pet_store::tasks::SettleOutcome::Written);
    let events = store.read_all_events(SESSION, BRANCH).expect("events");
    let before = events
        .iter()
        .find(|event| event.event_id == "event:before-restart")
        .expect("pre-restart event");
    assert_eq!(before.identity.instance_epoch, 1);
    let result = events
        .iter()
        .find(|event| {
            event.payload.get("kind").and_then(|value| value.as_str()) == Some("task_result")
        })
        .expect("task result lane event");
    assert_eq!(
        result.identity.instance_epoch, 2,
        "the result lane names the current instance: {:?}",
        result.identity
    );
    assert_eq!(result.identity.instance_id, "instance:2");
    assert_eq!(result.identity.backend_id, "backend:local-harness");
    assert_eq!(result.identity.session_id, SESSION);
    assert_eq!(result.identity.branch_id, BRANCH);
    assert_eq!(result.identity.turn_id.as_deref(), Some(TURN));

    assert!(store
        .task_accept_result_in_scope(
            SESSION,
            BRANCH,
            TURN,
            "task:lane",
            1,
            "2026-12-21T00:03:00.000Z",
        )
        .expect("acceptance"));
    let events = store.read_all_events(SESSION, BRANCH).expect("events");
    let accepted = events
        .iter()
        .find(|event| {
            event.payload.get("kind").and_then(|value| value.as_str())
                == Some("task_result_accepted")
        })
        .expect("acceptance lane event");
    assert_eq!(
        accepted.identity.instance_epoch, 2,
        "the acceptance names the current instance: {:?}",
        accepted.identity
    );
    assert_eq!(accepted.identity.instance_id, "instance:2");
    assert_eq!(accepted.identity.backend_id, "backend:local-harness");
    assert_eq!(accepted.identity.session_id, SESSION);
    assert_eq!(accepted.identity.branch_id, BRANCH);
    assert_eq!(accepted.identity.turn_id.as_deref(), Some(TURN));
    let _ = store;
    let _ = std::fs::remove_dir_all(&root);
}
