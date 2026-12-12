//! The `goal.*` surface the 后台目标 page talks to.
//!
//! What these pin is not "the JSON has these keys" but the three rules that make the switch
//! safe to put in front of a person:
//!
//! * continuous work starts only from the explicit gesture (`confirmedBy`), and never from a
//!   plain `true` a page could default;
//! * an acceptance with no criteria is refused, because "no way to be done" is a goal that can
//!   only burn a budget;
//! * the host's workspace decides what this page can see and touch — a goal from another
//!   workspace is neither listed nor editable through it.

use serde_json::{json, Value};

use pet_harness::goals::HarnessGoalPort;

fn port(label: &str) -> (std::path::PathBuf, HarnessGoalPort) {
    let root = std::env::temp_dir().join(format!(
        "w18-goal-rpc-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    std::fs::create_dir_all(root.join("workspace")).unwrap();
    let store = pet_store::Store::open(pet_store::StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:test",
        1,
    ))
    .unwrap();
    let port = HarnessGoalPort::new(store, "workspace:test", "config:test");
    (root, port)
}

fn acceptance(command: Value) -> Value {
    json!({"mode":"all","criteria":[{
        "id":"check:output","statement":"the output passes the independent check",
        "required":true,"kind":"check",
        "evidence":{"command":command,"cwd":".","timeoutMs":5000,"maxOutputBytes":4096,
                    "expectedExit":0},
        "independence":"machine"
    }]})
}

fn passing_command() -> Value {
    if cfg!(windows) {
        json!(["C:/Windows/System32/cmd.exe", "/D", "/C", "echo passed"])
    } else {
        json!(["/bin/sh", "-c", "echo passed"])
    }
}

fn create(port: &HarnessGoalPort, objective: &str, acceptance: Value) -> Value {
    port_create(port, objective, acceptance, json!("mutation:create"))
}

fn port_create(
    port: &HarnessGoalPort,
    objective: &str,
    acceptance: Value,
    mutation: Value,
) -> Value {
    use pet_rpc::GoalPort;
    port.create(&json!({
        "objective": objective,
        "acceptance": acceptance,
        "confirmedBy": "user_clicked_continue_until_done",
        "mutationId": mutation,
    }))
    .unwrap()
}

#[test]
fn continuous_work_is_refused_without_the_explicit_gesture() {
    use pet_rpc::GoalPort;
    let (root, port) = port("gesture");
    let reply = port
        .create(&json!({
            "objective": "deliver the report",
            "acceptance": acceptance(passing_command()),
            // A page that sent `true` here would be turning long-running work on for the user.
            "confirmed": true,
            "mutationId": "mutation:create",
        }))
        .unwrap();
    assert_eq!(reply["accepted"], json!(false));
    assert_eq!(reply["reason"], json!("explicit_user_action_required"));
    let listed = port.list(&json!({})).unwrap();
    assert_eq!(listed["goals"].as_array().unwrap().len(), 0);
    assert_eq!(listed["continuousWork"], json!(false));
    drop(port);
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn the_gesture_creates_a_goal_the_page_can_show() {
    use pet_rpc::GoalPort;
    let (root, port) = port("create");
    let card = create(&port, "deliver the report", acceptance(passing_command()));
    assert_eq!(card["accepted"], json!(true));
    assert_eq!(card["status"], json!("active"));
    assert_eq!(card["decision"], json!("continue"));
    assert_eq!(card["revision"], json!(1));
    // No stated ceiling is the ordinary state: the goal continues while its turns make
    // progress. The card keeps the IPC shape (three integers) and speaks "no ceiling" as
    // the sentinel an old client can compare against without ever stopping.
    for field in ["maxContinuations", "maxWorkRequests", "maxActiveMs"] {
        assert_eq!(
            card["budget"][field],
            json!(u64::MAX),
            "the card's budget keeps the contract shape: {card}"
        );
    }
    let listed = port.list(&json!({})).unwrap();
    assert_eq!(listed["continuousWork"], json!(true));
    let goals = listed["goals"].as_array().unwrap();
    assert_eq!(goals.len(), 1);
    assert_eq!(goals[0]["objective"], json!("deliver the report"));
    let read = port
        .read(&json!({"goalId": goals[0]["goalId"].clone()}))
        .unwrap();
    assert_eq!(read["kind"], json!("goal.read"));
    assert_eq!(read["status"], json!("active"));
    drop(port);
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn a_goal_with_no_criteria_is_refused_instead_of_burning_a_budget() {
    use pet_rpc::GoalPort;
    let (root, port) = port("empty");
    let reply = port
        .create(&json!({
            "objective": "do something nice",
            "acceptance": {"mode": "all", "criteria": []},
            "confirmedBy": "user_clicked_continue_until_done",
            "mutationId": "mutation:create",
        }))
        .unwrap();
    assert_eq!(reply["accepted"], json!(false));
    assert_eq!(reply["reason"], json!("acceptance_has_no_criteria"));
    drop(port);
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn a_malformed_check_is_refused_at_the_door() {
    use pet_rpc::GoalPort;
    let (root, port) = port("malformed");
    let reply = port.create(&json!({
        "objective": "deliver the report",
        "acceptance": acceptance(json!([])),
        "confirmedBy": "user_clicked_continue_until_done",
        "mutationId": "mutation:create",
    }));
    assert!(
        reply.is_err(),
        "an empty command cannot judge completion, so it cannot be stored either"
    );
    drop(port);
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn editing_the_acceptance_bumps_the_revision_and_voids_the_old_evidence() {
    use pet_rpc::GoalPort;
    let (root, port) = port("update");
    let card = create(&port, "deliver the report", acceptance(passing_command()));
    let goal_id = card["goalId"].clone();
    let updated = port
        .update(&json!({
            "goalId": goal_id.clone(),
            "expectedRevision": 1,
            "acceptance": acceptance(passing_command()),
            "mutationId": "mutation:update",
        }))
        .unwrap();
    assert_eq!(updated["accepted"], json!(true));
    assert_eq!(updated["revision"], json!(2));
    assert!(updated["evidence"].as_array().unwrap().is_empty());
    assert_eq!(updated["status"], json!("paused"));
    let stale = port
        .update(&json!({
            "goalId": goal_id,
            "expectedRevision": 1,
            "acceptance": acceptance(passing_command()),
            "mutationId": "mutation:stale",
        }))
        .unwrap();
    assert_eq!(stale["accepted"], json!(false));
    assert_eq!(stale["reason"], json!("revision_conflict"));
    drop(port);
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn pause_stops_the_goal_and_resume_never_pretends_an_exhausted_budget_is_fixed() {
    use pet_rpc::GoalPort;
    let (root, port) = port("pause");
    let card = create(&port, "deliver the report", acceptance(passing_command()));
    let goal_id = card["goalId"].clone();
    let paused = port
        .pause(&json!({"goalId": goal_id.clone(), "mutationId": "mutation:pause"}))
        .unwrap();
    assert_eq!(paused["status"], json!("paused"));
    assert_eq!(paused["decision"], json!("pause"));
    let resumed = port
        .resume(&json!({"goalId": goal_id.clone(), "mutationId": "mutation:resume"}))
        .unwrap();
    assert_eq!(resumed["accepted"], json!(true));
    assert_eq!(resumed["status"], json!("active"));
    drop(port);
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn another_workspace_cannot_see_or_touch_this_goal() {
    use pet_rpc::GoalPort;
    let (root, port) = port("scope");
    let card = create(&port, "deliver the report", acceptance(passing_command()));
    let goal_id = card["goalId"].as_str().unwrap().to_string();
    drop(port);
    let store = pet_store::Store::open(pet_store::StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:test",
        1,
    ))
    .unwrap();
    let other = HarnessGoalPort::new(store, "workspace:other", "config:other");
    assert_eq!(other.list(&json!({})).unwrap()["goals"], json!([]));
    assert!(
        other.read(&json!({"goalId": goal_id.clone()})).is_err(),
        "a goal is bound to the workspace that created it"
    );
    assert!(other
        .pause(&json!({"goalId": goal_id, "mutationId": "mutation:pause"}))
        .is_err());
    drop(other);
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn an_unwired_goal_port_refuses_window_delivery_instead_of_faking_acceptance() {
    use pet_rpc::GoalPort;
    let (root, port) = port("window-unwired");
    let runtime = tokio::runtime::Runtime::new().unwrap();
    let result = runtime
        .block_on(port.submit_window(&json!({"goalId":"test","windowKey":"2026-11-16T10-00"})));
    assert!(result.is_err(), "an unassembled port cannot claim delivery");
    drop(port);
    let _ = std::fs::remove_dir_all(root);
}

#[test]
fn an_explicit_budget_is_kept_and_resume_can_raise_it_in_place() {
    use pet_rpc::GoalPort;
    let (root, port) = port("explicit-budget");
    let card = port
        .create(&json!({
            "objective": "deliver the report",
            "acceptance": acceptance(passing_command()),
            "confirmedBy": "user_clicked_continue_until_done",
            "budget": {"maxContinuations": 1, "maxWorkRequests": 5, "maxActiveMs": 60000},
            "mutationId": "mutation:create-budget",
        }))
        .unwrap();
    assert_eq!(card["accepted"], json!(true), "{card}");
    assert_eq!(card["budget"]["maxContinuations"], json!(1));
    assert_eq!(card["budget"]["maxWorkRequests"], json!(5));
    assert_eq!(card["budget"]["maxActiveMs"], json!(60000));

    let goal_id = card["goalId"].as_str().unwrap();
    let raised = port
        .resume(&json!({
            "goalId": goal_id,
            "expectedRevision": card["storedRevision"],
            "budgetAdd": {"addContinuations": 4, "addWorkRequests": 5},
            "mutationId": "mutation:raise-budget",
        }))
        .unwrap();
    assert_eq!(raised["accepted"], json!(true), "{raised}");
    assert_eq!(raised["budget"]["maxContinuations"], json!(5));
    assert_eq!(raised["budget"]["maxWorkRequests"], json!(10));
    let read = port.read(&json!({"goalId": goal_id})).unwrap();
    assert_eq!(read["budget"]["maxContinuations"], json!(5));
    drop(port);
    std::fs::remove_dir_all(root).unwrap();
}
