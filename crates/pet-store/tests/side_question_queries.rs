//! Read-only persistent queries for `/btw` side questions.

use std::path::{Path, PathBuf};

use pet_kernel::event::Category;
use pet_kernel::ids::Identity;
use pet_store::{NewEvent, Store, StoreOptions};
use serde_json::json;

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-store-side-question-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("create temp root");
    root
}

fn open(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root,
        "profile:test",
        "instance:writer",
        1,
    ))
    .expect("store opens")
}

fn identity(session: &str, branch: &str) -> Identity {
    Identity::new(
        "profile:test",
        "instance:writer",
        1,
        "backend:local-harness",
        session,
        branch,
    )
}

fn side_event(
    identity: &Identity,
    event_id: &str,
    side_question_id: &str,
    status: &str,
) -> NewEvent {
    let category = match status {
        "started" => Category::SideQuestionStarted,
        "completed" => Category::SideQuestionCompleted,
        "failed" => Category::SideQuestionFailed,
        _ => Category::SideQuestionCancelled,
    };
    NewEvent::new(
        event_id,
        category,
        identity,
        json!({
            "sideQuestionId": side_question_id,
            "questionPreview": "preview",
            "status": status,
            "cache": {"usedSnapshot": false},
            "durationMs": 0,
        }),
    )
}

#[test]
fn side_question_queries_are_scoped_by_session_branch_id_and_keep_event_order() {
    let root = temp_root("queries");
    let store = open(&root);
    let branch_a = identity("session:q", "branch:a");
    let branch_b = identity("session:q", "branch:b");
    let other_session = identity("session:other", "branch:a");

    let written = store
        .append_events(vec![
            side_event(&branch_a, "event:q-1-start", "side:q1", "started"),
            side_event(&branch_a, "event:q-1-done", "side:q1", "completed"),
            side_event(&branch_a, "event:q-2-done", "side:q2", "completed"),
            side_event(&branch_b, "event:q-1-b", "side:q1", "started"),
            side_event(&other_session, "event:q-other", "side:q1", "completed"),
        ])
        .expect("events appended");
    store
        .publish_through("session:q", "branch:a", 3)
        .expect("publish branch a");
    store
        .publish_through("session:q", "branch:b", 1)
        .expect("publish branch b");
    store
        .publish_through("session:other", "branch:a", 1)
        .expect("publish other session");
    assert_eq!(written.len(), 5);

    let in_a = store
        .side_question_events_in_branch(&branch_a, "side:q1")
        .expect("branch query");
    assert_eq!(in_a.len(), 2);
    assert_eq!(in_a[0].status, "started");
    assert_eq!(in_a[1].status, "completed");
    assert_eq!(in_a[0].branch_id, "branch:a");
    assert_eq!(in_a[1].branch_id, "branch:a");
    assert!(in_a[0].row_id < in_a[1].row_id);
    assert!(in_a.iter().all(|record| record.published));

    let in_session = store
        .side_question_events_in_session(&branch_a, "side:q1")
        .expect("session query");
    assert_eq!(in_session.len(), 3);
    let branches: Vec<&str> = in_session
        .iter()
        .map(|record| record.branch_id.as_str())
        .collect();
    assert_eq!(branches, vec!["branch:a", "branch:a", "branch:b"]);
    assert_eq!(
        in_session
            .iter()
            .filter(|record| record.branch_id == "branch:b")
            .map(|record| record.status.as_str())
            .collect::<Vec<_>>(),
        vec!["started"]
    );

    assert!(store
        .side_question_scope_has_event(&branch_a, "side:q1")
        .expect("scope check"));
    assert!(store
        .side_question_scope_has_event(&branch_a, "side:q2")
        .expect("scope check q2"));
    assert!(!store
        .side_question_scope_has_event(&branch_b, "side:q2")
        .expect("scope check missing"));
    assert!(!store
        .side_question_scope_has_event(&other_session, "side:q2")
        .expect("scope check other session"));

    let unpublished_identity = identity("session:q", "branch:c");
    store
        .append_events(vec![side_event(
            &unpublished_identity,
            "event:q-3-start",
            "side:q3",
            "started",
        )])
        .expect("unpublished append");
    assert!(store
        .side_question_scope_has_event(&unpublished_identity, "side:q3")
        .expect("unpublished scope check"));
    let unpublished = store
        .side_question_events_in_branch(&unpublished_identity, "side:q3")
        .expect("unpublished query");
    assert_eq!(unpublished.len(), 1);
    assert!(!unpublished[0].published);

    drop(store);
    let _ = std::fs::remove_dir_all(root);
}
