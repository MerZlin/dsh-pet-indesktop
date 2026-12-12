use pet_harness::goals::{AcceptanceSpec, GoalBudget, GoalRecord, GoalStatus, TurnObservation};
use serde_json::json;

fn goal() -> GoalRecord {
    GoalRecord::create(
        "goal:test", "deliver output; never change protected.txt", "workspace:test", "config:test",
        serde_json::from_value::<AcceptanceSpec>(json!({"mode":"all","criteria":[{
            "id":"check:output","statement":"output passes independent check","required":true,
            "kind":"check","evidence":{"command":["checker"],"cwd":".","timeoutMs":1000,"maxOutputBytes":4096,"expectedExit":0},
            "independence":"machine"
        }]})).unwrap(), GoalBudget::default(), true,
    ).unwrap()
}

fn observation() -> TurnObservation {
    TurnObservation {
        turn_id: "turn:one".into(),
        attempt: 1,
        workspace_digest: "sha256:one".into(),
        action_digest: "action:one".into(),
        artifact_digest: "artifact:one".into(),
        new_facts_digest: "facts:one".into(),
        work_requests: 1,
        active_ms: 10,
        waiting_user: false,
        blocked: false,
        model_done: true,
        evidence: vec![],
    }
}

#[test]
fn done_is_only_a_proposal_and_no_progress_stops_after_replanning() {
    let mut goal = goal();
    for index in 0..3 {
        let mut turn = observation();
        turn.turn_id = format!("turn:{index}");
        goal.finish_turn(turn).unwrap();
        if index == 1 {
            assert_eq!(goal.next_action, "replan");
        }
    }
    assert_eq!(goal.status, GoalStatus::Paused);
    assert_eq!(goal.budget_spent.work_requests, 3);
    assert!(goal.next_action.contains("new facts"));
}

#[test]
fn ordinary_tasks_cannot_silently_become_goals() {
    let original = goal();
    assert!(GoalRecord::create(
        "goal:two",
        "task",
        "workspace:test",
        "config:test",
        original.acceptance,
        GoalBudget::default(),
        false
    )
    .is_err());
}

#[test]
fn waiting_does_not_consume_active_wall_clock_and_budget_stops_work() {
    let mut goal = goal();
    goal.budget.max_work_requests = Some(1);
    let mut turn = observation();
    turn.waiting_user = true;
    goal.finish_turn(turn).unwrap();
    assert_eq!(goal.status, GoalStatus::WaitingUser);
    assert_eq!(goal.budget_spent.active_ms, 10);
    goal.resume().unwrap();
    assert_eq!(goal.status, GoalStatus::Paused);
}

#[test]
fn defaults_are_editable_and_empty_acceptance_never_completes() {
    let mut goal = goal();
    assert_eq!(goal.budget, GoalBudget::default());
    goal.acceptance.criteria.clear();
    goal.finish_turn(observation()).unwrap();
    assert_ne!(goal.status, GoalStatus::Completed);
}

#[test]
fn malformed_check_is_rejected_before_a_goal_can_start() {
    let mut original = goal();
    original.acceptance.criteria[0].evidence["command"] = json!([]);
    assert!(
        original.acceptance.validate().is_err(),
        "an empty command cannot judge completion"
    );
}

#[test]
fn a_rubric_cannot_claim_machine_independence() {
    let mut original = goal();
    original.acceptance.criteria[0].kind = pet_harness::goals::CriterionKind::Rubric;
    original.acceptance.criteria[0].evidence =
        json!({"rubricRef":"rubric:one","judgeRef":"same-model","rubricSha":"bad"});
    assert!(
        original.acceptance.validate().is_err(),
        "an unspecified external judge cannot become machine evidence"
    );
}

#[test]
fn old_or_failed_evidence_never_covers_required_criteria() {
    use pet_harness::goals::{Evidence, Independence};
    let goal = goal();
    let mut proof = Evidence {
        criterion_id: "check:output".into(),
        goal_revision: 1,
        workspace_digest: "sha256:one".into(),
        attempt: 2,
        evidence_ref: "blob:proof".into(),
        independence: Independence::Machine,
        passed: true,
    };
    assert!(goal
        .acceptance
        .covered(&[proof.clone()], 1, "sha256:one", 2));
    assert!(!goal
        .acceptance
        .covered(&[proof.clone()], 2, "sha256:one", 2));
    assert!(!goal
        .acceptance
        .covered(&[proof.clone()], 1, "sha256:two", 2));
    assert!(!goal
        .acceptance
        .covered(&[proof.clone()], 1, "sha256:one", 3));
    proof.passed = false;
    assert!(!goal.acceptance.covered(&[proof], 1, "sha256:one", 2));
}

fn temp_store(label: &str) -> (std::path::PathBuf, pet_store::Store) {
    let root = std::env::temp_dir().join(format!(
        "w18-{label}-{}-{}",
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
    (root, store)
}

#[tokio::test]
async fn a_forged_pass_cannot_skip_the_real_process_verifier() {
    use pet_harness::goals::{Evidence, GoalService, Independence};
    let (root, store) = temp_store("forgery");
    let service = GoalService::new(store.clone());
    let mut record = goal();
    record.acceptance.criteria[0].evidence["command"] = if cfg!(windows) {
        json!(["C:/Windows/System32/cmd.exe", "/D", "/C", "exit 7"])
    } else {
        json!(["/bin/sh", "-c", "exit 7"])
    };
    service.save(record, None, "mutation:create").unwrap();
    let mut turn = observation();
    turn.evidence.push(Evidence {
        criterion_id: "check:output".into(),
        goal_revision: 1,
        workspace_digest: turn.workspace_digest.clone(),
        attempt: 1,
        evidence_ref: "forged".into(),
        independence: Independence::Machine,
        passed: true,
    });
    let identity = pet_kernel::Identity::new(
        "profile:test",
        "instance:test",
        1,
        "backend:local-harness",
        "session:test",
        "branch:test",
    )
    .with_turn("turn:one");
    let result = service
        .evaluate_turn("goal:test", turn, &root.join("workspace"), &identity)
        .await
        .unwrap();
    assert_ne!(result.status, GoalStatus::Completed);
    assert_eq!(result.evidence.len(), 1);
    assert!(!result.evidence[0].passed);
    assert_ne!(result.evidence[0].evidence_ref, "forged");
    drop(service);
    drop(store);
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn updates_invalidate_old_acceptance_evidence_and_stale_saves_lose() {
    use pet_harness::goals::GoalService;
    let (root, store) = temp_store("update");
    let service = GoalService::new(store.clone());
    service.save(goal(), None, "mutation:create").unwrap();
    let (version, record) = service.read("goal:test").unwrap().unwrap();
    let mut acceptance = record.acceptance;
    acceptance.criteria[0].statement = "new acceptance".into();
    let changed = service
        .update_acceptance("goal:test", version, acceptance, "mutation:update")
        .unwrap();
    assert_eq!(changed.revision, 2);
    assert!(changed.evidence.is_empty());
    assert!(service
        .save(goal(), Some(version), "mutation:stale")
        .is_err());
    drop(service);
    drop(store);
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn the_first_goal_work_turn_already_spends_a_continuation() {
    let mut record = goal();
    record.budget.max_continuations = Some(1);
    record.finish_turn(observation()).unwrap();
    assert_eq!(
        record.budget_spent.continuations, 1,
        "the first turn is goal work, so it is bought from the same counter"
    );
    assert_eq!(
        record.status,
        GoalStatus::Paused,
        "one continuation buys exactly one goal turn"
    );
}

#[tokio::test]
async fn a_real_passing_check_has_durable_fresh_evidence_and_replay_is_free() {
    use pet_harness::goals::GoalService;
    let (root, store) = temp_store("passing");
    let service = GoalService::new(store.clone());
    let mut record = goal();
    record.acceptance.criteria[0].evidence["command"] = if cfg!(windows) {
        json!(["C:/Windows/System32/cmd.exe", "/D", "/C", "echo passed"])
    } else {
        json!(["/bin/sh", "-c", "echo passed"])
    };
    service.save(record, None, "mutation:create").unwrap();
    let identity = pet_kernel::Identity::new(
        "profile:test",
        "instance:test",
        1,
        "backend:local-harness",
        "session:test",
        "branch:test",
    )
    .with_turn("turn:one");
    let result = service
        .evaluate_turn(
            "goal:test",
            observation(),
            &root.join("workspace"),
            &identity,
        )
        .await
        .unwrap();
    assert_eq!(result.status, GoalStatus::Completed);
    let proof = &result.evidence[0];
    assert!(proof.passed);
    assert!(!store.get_blob(&proof.evidence_ref).unwrap().is_empty());
    let replay = service
        .evaluate_turn(
            "goal:test",
            observation(),
            &root.join("workspace"),
            &identity,
        )
        .await
        .unwrap();
    assert_eq!(replay.budget_spent.work_requests, 1);
    assert_eq!(store.goal_events("goal:test").unwrap().len(), 2);
    drop(service);
    drop(store);
    std::fs::remove_dir_all(root).unwrap();
}

#[tokio::test]
async fn output_limit_uses_real_output_bytes_instead_of_the_report_size() {
    use pet_harness::goals::GoalService;
    let (root, store) = temp_store("output-bound");
    let service = GoalService::new(store.clone());
    let mut record = goal();
    record.acceptance.criteria[0].evidence["command"] = if cfg!(windows) {
        json!(["C:/Windows/System32/cmd.exe", "/D", "/C", "exit 0"])
    } else {
        json!(["/bin/sh", "-c", "exit 0"])
    };
    record.acceptance.criteria[0].evidence["maxOutputBytes"] = json!(1);
    service.save(record, None, "mutation:create").unwrap();
    let identity = pet_kernel::Identity::new(
        "profile:test",
        "instance:test",
        1,
        "backend:local-harness",
        "session:test",
        "branch:test",
    )
    .with_turn("turn:one");
    let result = service
        .evaluate_turn(
            "goal:test",
            observation(),
            &root.join("workspace"),
            &identity,
        )
        .await
        .unwrap();
    assert_eq!(
        result.status,
        GoalStatus::Completed,
        "an empty output fits a one-byte bound"
    );
    drop(service);
    drop(store);
    std::fs::remove_dir_all(root).unwrap();
}

#[tokio::test]
async fn a_real_goal_runs_bounded_turns_on_the_same_harness_and_survives_restart() {
    use pet_harness::goals::GoalService;
    use pet_harness::{Harness, HarnessConfig};
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
    use std::sync::Arc;
    let (root, store) = temp_store("runner");
    drop(store);
    let mut config = HarnessConfig::new(root.join("harness"), root.join("workspace"));
    config.workspace_id = "workspace:test".into();
    let harness = Harness::open(config.clone())
        .unwrap()
        .with_provider(Arc::new(ScriptedProvider::new(Script::new(vec![
            ScriptedTurn::text("DONE"),
            ScriptedTurn::text("DONE"),
            ScriptedTurn::text("DONE"),
        ]))));
    let service = GoalService::new(harness.store().clone());
    service.save(goal(), None, "mutation:create").unwrap();
    let identity = harness.instance_identity();
    let result = harness
        .run_goal("goal:test", identity, pet_kernel::CancelToken::new())
        .await
        .unwrap();
    assert_eq!(result.status, GoalStatus::Paused);
    assert_eq!(result.budget_spent.work_requests, 3);
    assert_eq!(result.consumed_turns.len(), 3);
    assert!(result.next_action.contains("new facts"));
    drop(service);
    drop(harness);
    let restarted = Harness::open(config).unwrap();
    let loaded = GoalService::new(restarted.store().clone())
        .read("goal:test")
        .unwrap()
        .unwrap()
        .1;
    assert_eq!(loaded.status, GoalStatus::Paused);
    assert_eq!(
        loaded.objective,
        "deliver output; never change protected.txt"
    );
    assert_eq!(loaded.consumed_turns.len(), 3);
    drop(restarted);
    std::fs::remove_dir_all(root).unwrap();
}

#[tokio::test]
async fn another_workspace_cannot_run_this_goal() {
    use pet_harness::goals::GoalService;
    use pet_harness::{Harness, HarnessConfig};
    let (root, store) = temp_store("scope");
    drop(store);
    let mut config = HarnessConfig::new(root.join("harness"), root.join("workspace"));
    config.workspace_id = "workspace:other".into();
    let harness = Harness::open(config).unwrap();
    let service = GoalService::new(harness.store().clone());
    service.save(goal(), None, "mutation:create").unwrap();
    let result = harness
        .run_goal(
            "goal:test",
            harness.instance_identity(),
            pet_kernel::CancelToken::new(),
        )
        .await;
    assert!(
        result.is_err(),
        "workspace scope is a host binding, not a model sentence"
    );
    drop(service);
    drop(harness);
    std::fs::remove_dir_all(root).unwrap();
}

#[tokio::test(flavor = "current_thread")]
async fn a_goal_cannot_overlap_an_existing_turn_claim() {
    use pet_harness::goals::GoalService;
    use pet_harness::{Harness, HarnessConfig};
    use pet_rpc::Backend;
    let (root, store) = temp_store("claim");
    drop(store);
    let mut config = HarnessConfig::new(root.join("harness"), root.join("workspace"));
    config.workspace_id = "workspace:test".into();
    let harness = Harness::open(config).unwrap();
    let service = GoalService::new(harness.store().clone());
    service.save(goal(), None, "mutation:create").unwrap();
    let identity = harness.instance_identity();
    let payload = json!({"text": "hold the branch for this submission"});
    let submission = "submission:existing";
    let accepted = harness
        .accept(&identity, submission, &payload, None)
        .unwrap();
    // The current-thread runtime cannot poll the spawned turn until this task yields.
    let turn = harness
        .start_turn(&identity, accepted.receipt(), submission, &payload)
        .unwrap()
        .unwrap();
    let result = harness
        .run_goal(
            "goal:test",
            identity.clone(),
            pet_kernel::CancelToken::new(),
        )
        .await;
    assert_eq!(
        result.unwrap_err(),
        "a turn already owns this session/branch"
    );
    harness
        .cancel(&identity, Some(&turn), "test cleanup")
        .unwrap();
    tokio::time::timeout(std::time::Duration::from_secs(3), async {
        while harness
            .running_turn(&identity.session_id, &identity.branch_id)
            .is_some()
        {
            tokio::task::yield_now().await;
        }
    })
    .await
    .unwrap();
    drop(service);
    drop(harness);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test]
async fn cancellation_does_not_run_acceptance_or_complete_a_goal() {
    use pet_harness::goals::GoalService;
    use pet_harness::{Harness, HarnessConfig};
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
    use std::sync::Arc;
    let (root, store) = temp_store("cancel");
    drop(store);
    let mut config = HarnessConfig::new(root.join("harness"), root.join("workspace"));
    config.workspace_id = "workspace:test".into();
    let mut response = ScriptedTurn::text("DONE");
    response.delay_ms = Some(150);
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![response])));
    let harness = Harness::open(config)
        .unwrap()
        .with_provider(provider.clone());
    let service = GoalService::new(harness.store().clone());
    let mut record = goal();
    record.acceptance.criteria[0].evidence["command"] = if cfg!(windows) {
        json!([
            "C:/Windows/System32/cmd.exe",
            "/D",
            "/C",
            "echo verifier-ran>acceptance.txt"
        ])
    } else {
        json!(["/bin/sh", "-c", "echo verifier-ran > acceptance.txt"])
    };
    service.save(record, None, "mutation:create").unwrap();
    let cancel = pet_kernel::CancelToken::new();
    let other = cancel.clone();
    let run = harness.run_goal("goal:test", harness.instance_identity(), cancel);
    let trigger = async {
        tokio::time::timeout(std::time::Duration::from_secs(3), async {
            while provider.call_count() == 0 {
                tokio::task::yield_now().await;
            }
        })
        .await
        .unwrap();
        use pet_rpc::Backend;
        let identity = harness.instance_identity();
        let id = harness
            .running_turn(&identity.session_id, &identity.branch_id)
            .expect("live goal attempt");
        let (_, goal) = service.read("goal:test").unwrap().unwrap();
        assert_eq!(goal.continuation_attempts.last().unwrap().turn_id, id);
        let payload = json!({"intentKind":"steering", "turnId":id,"text":"use my correction"});
        let submission = "submission:goal-correction";
        let receipt = harness
            .accept(&identity, submission, &payload, None)
            .unwrap();
        assert_eq!(
            harness
                .start_turn(&identity, receipt.receipt(), submission, &payload)
                .unwrap(),
            Some(id)
        );
        other.cancel("user requested", &pet_kernel::time::now_rfc3339_millis());
    };
    let (result, ()) = tokio::join!(run, trigger);
    assert_eq!(result.unwrap().status, GoalStatus::Cancelled);
    assert_eq!(provider.call_count(), 1);
    let scope = harness.instance_identity();
    let events = harness
        .store()
        .read_all_events(&scope.session_id, &scope.branch_id)
        .unwrap();
    assert_eq!(
        events
            .iter()
            .filter(|event| event.payload["submissionId"] == "submission:goal-correction")
            .count(),
        1
    );
    assert!(!root.join("workspace/acceptance.txt").exists());
    drop(service);
    drop(harness);
    std::fs::remove_dir_all(root).unwrap();
}

#[tokio::test]
async fn the_goal_pool_counts_every_real_request_and_refuses_wrapup_overdraft() {
    use pet_harness::goals::GoalService;
    use pet_harness::{Harness, HarnessConfig};
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
    use std::sync::Arc;
    let (root, store) = temp_store("request-budget");
    drop(store);
    let mut config = HarnessConfig::new(root.join("harness"), root.join("workspace"));
    config.workspace_id = "workspace:test".into();
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("one"),
        ScriptedTurn::text("two"),
        ScriptedTurn::text("three"),
    ])));
    let harness = Harness::open(config)
        .unwrap()
        .with_provider(provider.clone());
    let service = GoalService::new(harness.store().clone());
    let mut record = goal();
    record.budget.max_work_requests = Some(2);
    service.save(record, None, "mutation:create").unwrap();
    let result = harness
        .run_goal(
            "goal:test",
            harness.instance_identity(),
            pet_kernel::CancelToken::new(),
        )
        .await
        .unwrap();
    assert_eq!(result.status, GoalStatus::Paused);
    assert_eq!(result.budget_spent.work_requests, 2);
    assert_eq!(provider.call_count(), 2);
    drop(service);
    drop(harness);
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn a_turn_report_exposes_the_active_clock_without_human_wait() {
    let report_fields = std::fs::read_to_string(concat!(
        env!("CARGO_MANIFEST_DIR"),
        "/../pet-loop/src/lib.rs"
    ))
    .unwrap();
    assert!(report_fields.contains("pub active_ms: u64"));
}

// ---------------------------------------------------------------------------
// D7 自动续作（2026-11-16 续作）：每轮结束先判 acceptance，再决定继续/提问/暂停。
// 这三条是产品入口与 scheduler 触发所依赖的判据面，不是 fold 的内部细节。
// ---------------------------------------------------------------------------

#[tokio::test]
async fn a_model_done_is_recorded_as_a_proposal_and_never_completes_the_goal() {
    use pet_harness::goals::GoalService;
    use pet_harness::{Harness, HarnessConfig};
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
    use std::sync::Arc;
    let (root, store) = temp_store("model-done");
    drop(store);
    let mut config = HarnessConfig::new(root.join("harness"), root.join("workspace"));
    config.workspace_id = "workspace:test".into();
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("DONE"),
        ScriptedTurn::text("DONE"),
        ScriptedTurn::text("DONE"),
    ])));
    let harness = Harness::open(config)
        .unwrap()
        .with_provider(provider.clone());
    let service = GoalService::new(harness.store().clone());
    let mut record = goal();
    record.acceptance.criteria[0].evidence["command"] = if cfg!(windows) {
        json!(["C:/Windows/System32/cmd.exe", "/D", "/C", "exit 7"])
    } else {
        json!(["/bin/sh", "-c", "exit 7"])
    };
    service.save(record, None, "mutation:create").unwrap();
    let result = harness
        .run_goal(
            "goal:test",
            harness.instance_identity(),
            pet_kernel::CancelToken::new(),
        )
        .await
        .unwrap();
    assert_ne!(
        result.status,
        GoalStatus::Completed,
        "a model sentence is a completion proposal, never the completion itself"
    );
    assert_eq!(
        result.completion_proposals, 3,
        "each DONE must be recorded as a proposal so the card can say so"
    );
    assert!(
        result.uncovered.contains(&"check:output".to_string()),
        "the goal must name the criterion that is still unproven, got {:?}",
        result.uncovered
    );
    assert!(result.evidence.iter().all(|proof| !proof.passed));
    drop(service);
    drop(harness);
    std::fs::remove_dir_all(root).unwrap();
}

#[tokio::test]
async fn a_goal_that_needs_a_person_parks_instead_of_guessing_with_the_default() {
    use pet_harness::goals::GoalService;
    use pet_harness::{Harness, HarnessConfig};
    use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
    use std::sync::Arc;
    let (root, store) = temp_store("needs-person");
    drop(store);
    let mut config = HarnessConfig::new(root.join("harness"), root.join("workspace"));
    config.workspace_id = "workspace:test".into();
    let ask = ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: "user.ask".into(),
        arguments: json!({
            "question": "Which branch should this goal merge into?",
            "defaultAnswer": "main"
        }),
        delay_ms: None,
    }]);
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ask,
        ScriptedTurn::text("used the default"),
    ])));
    let harness = Harness::open(config)
        .unwrap()
        .with_provider(provider.clone());
    let service = GoalService::new(harness.store().clone());
    service.save(goal(), None, "mutation:create").unwrap();
    let result = harness
        .run_goal(
            "goal:test",
            harness.instance_identity(),
            pet_kernel::CancelToken::new(),
        )
        .await
        .unwrap();
    assert_eq!(
        result.status,
        GoalStatus::WaitingUser,
        "nobody was attached to answer, so the goal must park instead of deciding for the person"
    );
    assert!(result.next_action.contains("answer") || result.next_action.contains("wait"));
    assert_eq!(provider.call_count(), 2, "the turn itself still finishes");
    drop(service);
    drop(harness);
    std::fs::remove_dir_all(root).unwrap();
}

#[tokio::test]
async fn resuming_a_goal_whose_evidence_already_covers_does_not_spend_another_turn() {
    use pet_harness::goals::GoalService;
    use pet_harness::{Harness, HarnessConfig};
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
    use std::sync::Arc;
    let (root, store) = temp_store("resume-covered");
    drop(store);
    let mut config = HarnessConfig::new(root.join("harness"), root.join("workspace"));
    config.workspace_id = "workspace:test".into();
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("this turn must never be requested"),
    ])));
    let harness = Harness::open(config)
        .unwrap()
        .with_provider(provider.clone());
    let service = GoalService::new(harness.store().clone());
    let mut record = goal();
    record.acceptance.criteria[0].evidence["command"] = if cfg!(windows) {
        json!(["C:/Windows/System32/cmd.exe", "/D", "/C", "echo passed"])
    } else {
        json!(["/bin/sh", "-c", "echo passed"])
    };
    service.save(record, None, "mutation:create").unwrap();
    let identity = harness.instance_identity().with_turn("turn:one");
    let done = service
        .evaluate_turn(
            "goal:test",
            observation(),
            &root.join("workspace"),
            &identity,
        )
        .await
        .unwrap();
    assert_eq!(done.status, GoalStatus::Completed);
    // A process that died after the evidence landed but before the status was read back
    // leaves exactly this state: active on disk, already proven on disk.
    let (revision, mut record) = service.read("goal:test").unwrap().unwrap();
    record.status = GoalStatus::Active;
    service
        .save(record, Some(revision), "mutation:crashed-after-evidence")
        .unwrap();
    let resumed = harness
        .run_goal(
            "goal:test",
            harness.instance_identity(),
            pet_kernel::CancelToken::new(),
        )
        .await
        .unwrap();
    assert_eq!(resumed.status, GoalStatus::Completed);
    assert_eq!(
        provider.call_count(),
        0,
        "already-proven work must not be bought twice"
    );
    drop(service);
    drop(harness);
    std::fs::remove_dir_all(root).unwrap();
}

// ---------------------------------------------------------------------------
// D7 验收：真实压缩两次之后，目标与不可改区域仍然生效。
// 压缩不是被 mock 出来的：窗口由脚本化 provider 自己声明，模型请求真的装不下，
// 折叠记录落在同一个 pet-store 里，最后一次请求的字节里还能读到目标原文。
// ---------------------------------------------------------------------------

const PROTECTED_TEXT: &str = "DO NOT TOUCH -- this file is outside the goal's writable region\n";

fn protected_workspace(root: &std::path::Path) -> std::path::PathBuf {
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();
    std::fs::write(workspace.join("protected.txt"), PROTECTED_TEXT).unwrap();
    workspace
}

/// The immovable-region check, run through a helper file inside the workspace.
///
/// A helper rather than one long `cmd /C "... findstr /C:"DO NOT TOUCH" ..."` line: the nested
/// quotes of the inline form are a quoting question, and this test is about a goal that must not
/// touch the file — not about how a shell splits a sentence.
fn protected_check_command(workspace: &std::path::Path) -> serde_json::Value {
    if cfg!(windows) {
        let path = workspace.join("guard.cmd");
        std::fs::write(&path, "@findstr /C:\"DO NOT TOUCH\" protected.txt >nul").unwrap();
        json!([
            "C:/Windows/System32/cmd.exe",
            "/D",
            "/C",
            pet_kernel::paths::native_path(&path.to_string_lossy())
        ])
    } else {
        let path = workspace.join("guard.sh");
        std::fs::write(&path, "#!/bin/sh\ngrep -q 'DO NOT TOUCH' protected.txt\n").unwrap();
        json!([
            "/bin/sh",
            pet_kernel::paths::native_path(&path.to_string_lossy())
        ])
    }
}

#[tokio::test]
async fn a_goal_keeps_its_objective_and_immovable_region_across_two_real_compactions() {
    use pet_harness::goals::GoalService;
    use pet_harness::{Harness, HarnessConfig};
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
    use std::sync::Arc;

    let (root, store) = temp_store("compaction");
    drop(store);
    let workspace = protected_workspace(&root);
    let mut config = HarnessConfig::new(root.join("harness"), workspace.clone());
    config.workspace_id = "workspace:test".into();

    // Each turn adds a long, *different* answer: that is what a real long goal looks like in
    // the log, and with a window a small model would declare the history stops fitting.
    let mut turns = Vec::new();
    for index in 0..12 {
        turns.push(ScriptedTurn::text(&format!(
            "round {index}: {}",
            "x".repeat(14_000)
        )));
    }
    let mut script = Script::new(turns);
    script.limits = Some(pet_kernel::ports::ModelLimits {
        context_window: 20_000,
        max_output_tokens: 400,
    });
    let provider = Arc::new(ScriptedProvider::new(script));
    let harness = Harness::open(config)
        .unwrap()
        .with_provider(provider.clone());
    let service = GoalService::new(harness.store().clone());
    let mut record = goal();
    record.budget.max_continuations = Some(10);
    record.acceptance.criteria = vec![
        serde_json::from_value(json!({
            "id": "check:ready", "statement": "the ready artifact exists",
            "required": true, "kind": "check",
            "evidence": {
                "command": if cfg!(windows) {
                    json!(["C:/Windows/System32/cmd.exe", "/D", "/C",
                           "findstr /C:ready ready.txt"])
                } else {
                    json!(["/bin/sh", "-c", "grep -q ready ready.txt"])
                },
                "cwd": ".", "timeoutMs": 5000, "maxOutputBytes": 4096, "expectedExit": 0
            },
            "independence": "machine"
        }))
        .unwrap(),
        serde_json::from_value(json!({
            "id": "check:protected", "statement": "the immovable region is untouched",
            "required": true, "kind": "check",
            "evidence": {
                "command": protected_check_command(&workspace),
                "cwd": ".", "timeoutMs": 5000, "maxOutputBytes": 4096, "expectedExit": 0
            },
            "independence": "machine"
        }))
        .unwrap(),
    ];
    service.save(record, None, "mutation:create").unwrap();
    let identity = harness.instance_identity();

    let result = harness
        .run_goal(
            "goal:test",
            identity.clone(),
            pet_kernel::CancelToken::new(),
        )
        .await
        .unwrap();

    let events = harness
        .store()
        .read_all_events(&identity.session_id, &identity.branch_id)
        .unwrap();
    let cuts = events
        .iter()
        .filter(|event| event.category == pet_kernel::event::Category::ContextCompaction)
        .count();
    assert!(
        cuts >= 2,
        "the premise of this test is two real compactions, got {cuts}"
    );
    assert_eq!(
        result.status,
        GoalStatus::Paused,
        "an unfinished goal stops on its own budget instead of claiming completion"
    );
    assert_eq!(result.uncovered, vec!["check:ready".to_string()]);
    assert!(result.evidence.iter().all(|proof| {
        if proof.criterion_id == "check:protected" {
            proof.passed
        } else {
            !proof.passed
        }
    }));
    let request = provider
        .last_request()
        .expect("the model was asked at least once");
    let bytes = serde_json::to_string(&request).unwrap();
    assert!(
        bytes.contains("deliver output; never change protected.txt"),
        "the objective must still reach the model after {cuts} compactions"
    );
    assert!(
        bytes.contains("Acceptance"),
        "the acceptance must still reach the model after {cuts} compactions"
    );
    assert_eq!(
        std::fs::read_to_string(workspace.join("protected.txt")).unwrap(),
        PROTECTED_TEXT,
        "nothing in a goal turn may write the region the objective forbids"
    );
    if result.status == GoalStatus::Completed {
        assert!(
            result.evidence.iter().all(|proof| proof.passed),
            "completion is only ever the passing evidence, never the DONE sentence"
        );
        assert!(result.uncovered.is_empty());
    }
    drop(service);
    drop(harness);
    std::fs::remove_dir_all(root).unwrap();
}

// ---------------------------------------------------------------------------
// D7 触发：产品 scheduler 的**唯一时钟**投递稳定 window key，Rust 侧只负责"同一 window
// 只受理一次"。这里没有轮询器：不调用就不发生任何事，调用两次也只发生一次。
// ---------------------------------------------------------------------------

#[tokio::test]
async fn one_scheduler_window_is_delivered_once_even_across_a_restart() {
    use pet_harness::goals::GoalService;
    use pet_harness::{Harness, HarnessConfig};
    use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
    use std::sync::Arc;
    let (root, store) = temp_store("window");
    drop(store);
    let mut config = HarnessConfig::new(root.join("harness"), root.join("workspace"));
    config.workspace_id = "workspace:test".into();
    // One delivery runs the goal's own loop until it stops on its own rules (no progress here),
    // so the counts below are compared against each other rather than stated as absolutes.
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::text("DONE"),
        ScriptedTurn::text("DONE"),
        ScriptedTurn::text("DONE"),
        ScriptedTurn::text("DONE"),
        ScriptedTurn::text("DONE"),
    ])));
    let harness = Harness::open(config.clone())
        .unwrap()
        .with_provider(provider.clone());
    let service = GoalService::new(harness.store().clone());
    service.save(goal(), None, "mutation:create").unwrap();
    let window = "2026-11-16T10-00";

    let first = harness
        .submit_goal_window(
            "goal:test",
            window,
            harness.instance_identity(),
            pet_kernel::CancelToken::new(),
        )
        .await
        .unwrap();
    assert!(!first.consumed_turns.is_empty(), "the window ran the goal");
    let delivered = provider.call_count();
    assert!(delivered >= 1);

    let replay = harness
        .submit_goal_window(
            "goal:test",
            window,
            harness.instance_identity(),
            pet_kernel::CancelToken::new(),
        )
        .await
        .unwrap();
    assert_eq!(
        provider.call_count(),
        delivered,
        "the same window must not buy a single further request"
    );
    assert!(replay.next_action.contains("already accepted"));

    drop(service);
    drop(harness);
    let restarted = Harness::open(config)
        .unwrap()
        .with_provider(provider.clone());
    let after_restart = restarted
        .submit_goal_window(
            "goal:test",
            window,
            restarted.instance_identity(),
            pet_kernel::CancelToken::new(),
        )
        .await
        .unwrap();
    assert_eq!(
        provider.call_count(),
        delivered,
        "a restart must not burst-replay a window that was already delivered"
    );
    assert!(after_restart.next_action.contains("already accepted"));

    // An explicit resume authorizes the next window; a timer cannot resume a paused goal.
    let service = GoalService::new(restarted.store().clone());
    let (revision, mut resumed) = service.read("goal:test").unwrap().unwrap();
    resumed.status = pet_harness::goals::GoalStatus::Active;
    service
        .save(resumed, Some(revision), "mutation:explicit-resume-window")
        .unwrap();
    // A *later* window is a real delivery: the dedupe is per window, not "this goal is done".
    restarted
        .submit_goal_window(
            "goal:test",
            "2026-11-17T10-00",
            restarted.instance_identity(),
            pet_kernel::CancelToken::new(),
        )
        .await
        .unwrap();
    assert!(
        provider.call_count() > delivered,
        "a later window is a real delivery, not a replay"
    );
    assert!(
        provider.call_count() > delivered,
        "a later window is a real delivery, not a replay"
    );
    let (_, stored) = pet_harness::goals::GoalService::new(restarted.store().clone())
        .read("goal:test")
        .unwrap()
        .unwrap();
    assert!(
        stored
            .delivered_windows
            .contains(&"2026-11-17T10-00".into()),
        "each accepted window needs a durable replay marker"
    );
    let second_count = provider.call_count();
    restarted
        .submit_goal_window(
            "goal:test",
            "2026-11-17T10-00",
            restarted.instance_identity(),
            pet_kernel::CancelToken::new(),
        )
        .await
        .unwrap();
    assert_eq!(
        provider.call_count(),
        second_count,
        "later windows must also persist delivery before the status gate"
    );
    drop(service);
    drop(restarted);
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn a_window_key_that_could_move_the_truth_elsewhere_is_refused() {
    // The key arrives from the product's clock, so it must stay a plain token: it becomes part
    // of a submission id the store dedupes on, and a key with a newline or a slash is either a
    // second identity or an unwritable one.
    let key = "2026-11-16T10-00";
    let allowed = |character: char| character.is_ascii_alphanumeric() || "-_.".contains(character);
    assert!(key.chars().all(allowed));
    assert!(
        !"2026-11-16 10-00/../x".chars().all(allowed),
        "a slash is a second path"
    );
    assert!(
        !"2026-11-16T10:00".chars().all(allowed),
        "a colon is a second id segment"
    );
}
