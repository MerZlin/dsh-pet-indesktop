use pet_harness::goals::{AcceptanceSpec, GoalBudget, GoalRecord, GoalService, GoalStatus};
use pet_harness::{Harness, HarnessConfig};
use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
use serde_json::json;
use std::sync::Arc;

#[tokio::test]
async fn continuations_are_reserved_durably_with_bounded_backoff_before_execution() {
    let root = std::env::temp_dir().join(format!(
        "w32-goal-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    std::fs::create_dir_all(root.join("workspace")).unwrap();
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.workspace_id = "workspace:test".into();
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("first"),
        ScriptedTurn::text("second"),
    ])));
    let harness = Harness::open(config.clone())
        .unwrap()
        .with_provider(provider.clone());
    let service = GoalService::new(harness.store().clone());
    let command = if cfg!(windows) {
        json!(["C:/Windows/System32/cmd.exe", "/D", "/C", "exit 7"])
    } else {
        json!(["/bin/sh", "-c", "exit 7"])
    };
    let acceptance: AcceptanceSpec = serde_json::from_value(json!({"mode":"all","criteria":[{"id":"check:ready","statement":"ready artifact exists; never modify protected.txt","required":true,"kind":"check","evidence":{"command":command,"cwd":".","timeoutMs":1000,"maxOutputBytes":4096,"expectedExit":0},"independence":"machine"}]})).unwrap();
    let record = GoalRecord::create(
        "goal:w32",
        "deliver ready; never modify protected.txt",
        "workspace:test",
        "config:test",
        acceptance,
        GoalBudget {
            max_continuations: Some(2),
            max_work_requests: Some(10),
            max_active_ms: Some(10000),
            ..GoalBudget::default()
        },
        true,
    )
    .unwrap();
    service.save(record, None, "create:w32").unwrap();
    let result = harness
        .run_goal(
            "goal:w32",
            harness.instance_identity(),
            pet_kernel::CancelToken::new(),
        )
        .await
        .unwrap();
    assert_eq!(result.status, GoalStatus::Paused);
    assert_eq!(provider.call_count(), 2);
    assert_eq!(
        result.budget_spent.continuations, 2,
        "two goal work turns, two continuations"
    );
    let events = harness.store().goal_events("goal:w32").unwrap();
    let reservations: Vec<_> = events
        .iter()
        .filter(|row| {
            row.document["continuationAttempts"]
                .as_array()
                .is_some_and(|items| items.len() == 2)
                && row.document["consumedTurns"].as_array().unwrap().len() == 1
        })
        .collect();
    assert!(
        !reservations.is_empty(),
        "the continuation must be recorded before its turn finishes"
    );
    let attempts = &reservations[0].document["continuationAttempts"];
    assert_eq!(attempts[1]["backoffMs"], json!(100));
    assert!(
        attempts[1]["startedAtMs"].as_u64().unwrap()
            >= attempts[1]["notBeforeMs"].as_u64().unwrap()
    );
    drop(service);
    drop(harness);
    let restarted = Harness::open(config)
        .unwrap()
        .with_provider(provider.clone());
    let loaded = GoalService::new(restarted.store().clone())
        .read("goal:w32")
        .unwrap()
        .unwrap()
        .1;
    assert_eq!(
        loaded.acceptance.criteria[0].statement,
        "ready artifact exists; never modify protected.txt"
    );
    let stopped = restarted
        .run_goal(
            "goal:w32",
            restarted.instance_identity(),
            pet_kernel::CancelToken::new(),
        )
        .await
        .unwrap();
    assert_eq!(stopped.status, GoalStatus::Paused);
    assert_eq!(provider.call_count(), 2);
    drop(restarted);
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn reconciled_interruption_resumes_with_a_new_identity_and_keeps_acceptance() {
    let acceptance: AcceptanceSpec = serde_json::from_value(json!({"mode":"all","criteria":[{"id":"check:guard","statement":"never modify protected.txt","required":true,"kind":"manual","evidence":{},"independence":"user_attested"}]})).unwrap();
    let mut record = GoalRecord::create(
        "goal:resume",
        "deliver ready",
        "workspace:test",
        "config:test",
        acceptance,
        GoalBudget::default(),
        true,
    )
    .unwrap();
    let mut document = serde_json::to_value(&record).unwrap();
    document["continuationAttempts"] =
        json!([{"turnId":"turn:interrupted","backoffMs":0,"notBeforeMs":0,"startedAtMs":1}]);
    record = serde_json::from_value(document).unwrap();
    record.status = GoalStatus::Blocked;
    record.resume().unwrap();
    assert_eq!(record.consumed_turns, vec!["turn:interrupted"]);
    assert_eq!(record.status, GoalStatus::Active);
    assert_eq!(
        record.acceptance.criteria[0].statement,
        "never modify protected.txt"
    );
    record.resume().unwrap();
    assert_eq!(record.consumed_turns.len(), 1);
}

fn bounded_record() -> GoalRecord {
    let acceptance: AcceptanceSpec = serde_json::from_value(json!({"mode":"all","criteria":[{"id":"check:ready","statement":"ready exists","required":true,"kind":"check","evidence":{"command":["checker"],"cwd":".","timeoutMs":1000,"maxOutputBytes":4096,"expectedExit":0},"independence":"machine"}]})).unwrap();
    GoalRecord::create(
        "goal:bounds",
        "deliver ready",
        "workspace:test",
        "config:test",
        acceptance,
        GoalBudget::default(),
        true,
    )
    .unwrap()
}

#[test]
fn an_over_budget_observation_cannot_claim_success_even_with_passing_evidence() {
    use pet_harness::goals::{Evidence, Independence, TurnObservation};
    let mut record = bounded_record();
    record.budget.max_work_requests = Some(1);
    record
        .finish_turn(TurnObservation {
            turn_id: "turn:over".into(),
            attempt: 1,
            workspace_digest: "workspace:one".into(),
            content_digest: "workspace:one".into(),
            action_digest: "action".into(),
            artifact_digest: "artifact".into(),
            new_facts_digest: "facts".into(),
            work_requests: 2,
            active_ms: 1,
            waiting_user: false,
            blocked: false,
            model_done: true,
            evidence: vec![Evidence {
                criterion_id: "check:ready".into(),
                goal_revision: 1,
                workspace_digest: "workspace:one".into(),
                attempt: 1,
                evidence_ref: "blob:proof".into(),
                independence: Independence::Machine,
                passed: true,
                proof_source: None,
            }],
        })
        .unwrap();
    assert_eq!(record.status, GoalStatus::Paused);
    assert!(record.next_action.contains("budget"));
}

#[test]
fn zero_continuations_buys_no_goal_work_turn_after_interruption() {
    let mut record = bounded_record();
    record.budget.max_continuations = Some(0);
    let mut document = serde_json::to_value(record).unwrap();
    document["continuationAttempts"] =
        json!([{"turnId":"turn:first","backoffMs":0,"notBeforeMs":0,"startedAtMs":1}]);
    let mut record: GoalRecord = serde_json::from_value(document).unwrap();
    record.status = GoalStatus::Blocked;
    record.resume().unwrap();
    assert_eq!(
        record.status,
        GoalStatus::Paused,
        "zero continuations buys no goal turn at all"
    );
    assert!(record.next_action.contains("budget"));
    assert_eq!(record.budget_spent.continuations, 0);
}

#[tokio::test]
async fn explicit_resume_after_restart_executes_a_fresh_turn_with_original_constraints() {
    let root = std::env::temp_dir().join(format!(
        "w32-restart-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    std::fs::create_dir_all(root.join("workspace")).unwrap();
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.workspace_id = "workspace:test".into();
    let harness = Harness::open(config.clone()).unwrap();
    let service = GoalService::new(harness.store().clone());
    let mut record = bounded_record();
    record.objective = "deliver ready; never modify protected.txt".into();
    record.acceptance.criteria[0].evidence["command"] = if cfg!(windows) {
        json!(["C:/Windows/System32/cmd.exe", "/D", "/C", "exit 0"])
    } else {
        json!(["/bin/sh", "-c", "exit 0"])
    };
    let mut document = serde_json::to_value(record).unwrap();
    document["continuationAttempts"] =
        json!([{"turnId":"turn:interrupted","backoffMs":0,"notBeforeMs":0,"startedAtMs":1}]);
    document["status"] = json!("blocked");
    service
        .save(
            serde_json::from_value(document).unwrap(),
            None,
            "create:interrupted",
        )
        .unwrap();
    drop(service);
    drop(harness);
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("DONE"),
    ])));
    let harness = Harness::open(config)
        .unwrap()
        .with_provider(provider.clone());
    let service = GoalService::new(harness.store().clone());
    let (version, mut record) = service.read("goal:bounds").unwrap().unwrap();
    record.resume().unwrap();
    service
        .save(record, Some(version), "resume:reconciled")
        .unwrap();
    let result = harness
        .run_goal(
            "goal:bounds",
            harness.instance_identity(),
            pet_kernel::CancelToken::new(),
        )
        .await
        .unwrap();
    assert_eq!(result.status, GoalStatus::Completed);
    assert_eq!(result.consumed_turns.len(), 1);
    assert_eq!(result.budget_spent.continuations, 1);
    let request = serde_json::to_string(&provider.last_request().unwrap()).unwrap();
    assert!(request.contains("never modify protected.txt"));
    assert!(request.contains("ready exists"));
    assert_eq!(provider.call_count(), 1);
    drop(service);
    drop(harness);
    std::fs::remove_dir_all(root).unwrap();
}

// ---------------------------------------------------------------------------
// Crash window and restart reconciliation
// ---------------------------------------------------------------------------

fn goal_with_manual_acceptance(id: &str, workspace_id: &str) -> GoalRecord {
    let acceptance: AcceptanceSpec = serde_json::from_value(json!({
        "mode": "all",
        "criteria": [{
            "id": "manual:review",
            "statement": "the user reviews the result",
            "required": true,
            "kind": "manual",
            "evidence": {},
            "independence": "user_attested"
        }]
    }))
    .unwrap();
    GoalRecord::create(
        id,
        "finish the report",
        workspace_id,
        "config:crash",
        acceptance,
        GoalBudget::default(),
        true,
    )
    .unwrap()
}

#[test]
fn a_reservation_without_a_turn_is_refunded_on_open() {
    let root = std::env::temp_dir().join(format!(
        "w32-goal-refund-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).unwrap();
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.workspace_id = "workspace:test".into();
    let harness = Harness::open(config.clone()).unwrap();
    let service = GoalService::new(harness.store().clone());
    let mut goal = goal_with_manual_acceptance("goal:refund", "workspace:test");
    goal.budget_spent.continuations = 1;
    goal.continuation_attempts = vec![pet_harness::goals::fold::ContinuationAttempt {
        turn_id: "turn:never-started".into(),
        backoff_ms: 0,
        not_before_ms: 0,
        started_at_ms: 1,
    }];
    service.save(goal, None, "create:refund").unwrap();
    drop(service);
    drop(harness);

    let reopened = Harness::open(config).unwrap();
    let saved = GoalService::new(reopened.store().clone())
        .read("goal:refund")
        .unwrap()
        .unwrap()
        .1;
    assert_eq!(
        saved.budget_spent.continuations, 0,
        "a reservation whose turn row never committed was not a turn"
    );
    assert!(saved.continuation_attempts.is_empty());
    assert_eq!(saved.status, GoalStatus::Active);
    drop(reopened);
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn an_admitted_turn_without_a_terminal_blocks_and_never_invents_a_last_turn() {
    let root = std::env::temp_dir().join(format!(
        "w32-goal-interrupted-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).unwrap();
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.workspace_id = "workspace:test".into();
    let harness = Harness::open(config.clone()).unwrap();
    let service = GoalService::new(harness.store().clone());
    let mut goal = goal_with_manual_acceptance("goal:interrupted", "workspace:test");
    goal.budget_spent.continuations = 1;
    goal.continuation_attempts = vec![pet_harness::goals::fold::ContinuationAttempt {
        turn_id: "turn:orphan".into(),
        backoff_ms: 0,
        not_before_ms: 0,
        started_at_ms: 1,
    }];
    service.save(goal, None, "create:interrupted").unwrap();
    let identity = harness.instance_identity();
    harness
        .store()
        .record_turn_start(&identity, "turn:orphan", Some("submission:orphan"))
        .unwrap();
    drop(service);
    drop(harness);

    let reopened = Harness::open(config).unwrap();
    let saved = GoalService::new(reopened.store().clone())
        .read("goal:interrupted")
        .unwrap()
        .unwrap()
        .1;
    assert_eq!(saved.status, GoalStatus::Blocked);
    assert!(
        saved.next_action.contains("resume"),
        "an interrupted continuation must leave a visible reason: {}",
        saved.next_action
    );
    assert_eq!(
        saved.budget_spent.continuations, 1,
        "the paid turn stays paid"
    );
    assert!(saved.consumed_turns.contains(&"turn:orphan".to_string()));
    if saved.last_turn_id.as_deref() == Some("turn:orphan") {
        let turn = reopened
            .store()
            .turn("turn:orphan")
            .unwrap()
            .expect("the named turn exists");
        assert!(
            turn.terminal_event_id.is_some(),
            "lastTurnId may only name a turn that actually reached a terminal"
        );
    }
    drop(reopened);
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn an_admitted_terminal_without_a_fold_blocks_without_inventing_evidence() {
    let root = std::env::temp_dir().join(format!(
        "w32-goal-unfolded-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).unwrap();
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.workspace_id = "workspace:test".into();
    let harness = Harness::open(config.clone()).unwrap();
    let service = GoalService::new(harness.store().clone());
    let mut goal = goal_with_manual_acceptance("goal:unfolded", "workspace:test");
    goal.budget_spent.continuations = 1;
    goal.continuation_attempts = vec![pet_harness::goals::fold::ContinuationAttempt {
        turn_id: "turn:unfolded".into(),
        backoff_ms: 0,
        not_before_ms: 0,
        started_at_ms: 1,
    }];
    service.save(goal, None, "create:unfolded").unwrap();
    let identity = harness.instance_identity();
    harness
        .store()
        .record_turn_start(&identity, "turn:unfolded", Some("submission:unfolded"))
        .unwrap();
    harness
        .store()
        .record_turn_terminal("turn:unfolded", "completed", "event:terminal-unfolded")
        .unwrap();
    drop(service);
    drop(harness);

    let reopened = Harness::open(config).unwrap();
    let saved = GoalService::new(reopened.store().clone())
        .read("goal:unfolded")
        .unwrap()
        .unwrap()
        .1;
    assert_eq!(saved.status, GoalStatus::Blocked);
    assert!(
        saved.next_action.contains("without being judged"),
        "{}",
        saved.next_action
    );
    assert_eq!(saved.budget_spent.continuations, 1);
    assert_eq!(saved.evidence.len(), 0, "no evidence may be invented");
    assert_eq!(saved.last_turn_id.as_deref(), Some("turn:unfolded"));
    drop(reopened);
    std::fs::remove_dir_all(root).unwrap();
}
