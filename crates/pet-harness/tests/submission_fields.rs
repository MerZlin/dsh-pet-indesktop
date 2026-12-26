//! Submission fields are declarations, not values the host may reinterpret.
//!
//! `submit-acceptance.md` distinguishes an absent field from `null`, and closes both the
//! type and the vocabulary of every consumed field. These cases drive `Harness::run_once`
//! so a bad value is rejected before it can change session state or reach a provider.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::{CancelToken, DedupKey, Identity};
use pet_loop::{ApprovalDecision, NullDisplay, ScriptedBroker, SharedSteering, TurnControl};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_rpc::Backend;
use serde_json::{json, Value};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-submission-fields-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn control() -> TurnControl {
    TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    }
}

fn harness(root: &Path, target: &Path) -> Harness {
    let workspace = root.join("workspace");
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.loop_config.progress = pet_loop::progress::ProgressLimits {
        max_stall_steps: 2,
        max_repeats: 2,
        max_consecutive_failures: 2,
        cumulative_repeat_warning_thresholds: vec![],
        repeat_warning_thresholds: vec![],
        stall_warning_thresholds: vec![],
        failure_warning_thresholds: vec![],
    };
    let script = Script::new(
        (0..4)
            .map(|_| {
                ScriptedTurn::tool_use(vec![ScriptedToolCall {
                    name: "fs.write".to_string(),
                    arguments: json!({"path": display(target), "content": "must not be written"}),
                    delay_ms: None,
                }])
            })
            .collect(),
    );
    Harness::open(config)
        .expect("harness opens")
        .with_workflow(ApprovalPolicy::Allow)
        .with_provider(Arc::new(ScriptedProvider::new(script)))
}

fn identity(harness: &Harness) -> Identity {
    let config = harness.config();
    Identity::new(
        &config.profile_id,
        &config.instance_id,
        config.instance_epoch,
        &config.backend_id,
        "session:fields",
        "branch:main",
    )
}

fn rpc_start_turn(
    harness: &Harness,
    identity: &Identity,
    submission_id: &str,
    payload: &Value,
) -> Result<Option<String>, pet_rpc::RpcFault> {
    let receipt = match Backend::accept(harness, identity, submission_id, payload, None)? {
        pet_kernel::AcceptOutcome::New(receipt) | pet_kernel::AcceptOutcome::Duplicate(receipt) => {
            receipt
        }
        pet_kernel::AcceptOutcome::Conflict { .. } => panic!("unexpected submission conflict"),
    };
    Backend::start_turn(harness, identity, &receipt, submission_id, payload)
}

async fn wait_for_turn(harness: &Harness, turn_id: &str) {
    tokio::time::timeout(std::time::Duration::from_secs(30), async {
        loop {
            if harness
                .store()
                .read_turn_terminal("session:fields", "branch:main", Some(turn_id))
                .expect("read RPC turn terminal")
                .is_some()
                && Backend::running_turn(harness, "session:fields", "branch:main").as_deref()
                    != Some(turn_id)
            {
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(10)).await;
        }
    })
    .await
    .expect("the RPC turn settles");
}

#[tokio::test(flavor = "multi_thread")]
async fn completed_rpc_duplicate_replays_without_grant_or_new_turn() {
    let root = temp_root("rpc-idempotent-complete");
    let target = root.join("workspace").join("once.txt");
    let workspace = root.join("workspace");
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.loop_config.budget.max_model_requests = Some(4);
    config.loop_config.progress = pet_loop::progress::ProgressLimits {
        max_stall_steps: 2,
        max_repeats: 2,
        max_consecutive_failures: 2,
        cumulative_repeat_warning_thresholds: vec![],
        repeat_warning_thresholds: vec![],
        stall_warning_thresholds: vec![],
        failure_warning_thresholds: vec![],
    };
    let script = Script::new(
        (0..4)
            .map(|_| {
                ScriptedTurn::tool_use(vec![ScriptedToolCall {
                    name: "fs.write".to_string(),
                    arguments: json!({"path": display(&target), "content": "must not be written"}),
                    delay_ms: None,
                }])
            })
            .collect(),
    );
    let harness = Harness::open(config)
        .expect("harness opens")
        .with_workflow(ApprovalPolicy::Allow)
        .with_provider(Arc::new(ScriptedProvider::new(script)));
    let identity = identity(&harness);
    harness
        .run_once(
            identity.clone().with_turn("turn:prior"),
            "submission:prior",
            &json!({"text": "prior turn"}),
            control(),
        )
        .await
        .expect("prior round exists for the grant");
    let payload = json!({
        "text": "write once",
        "budgetTopUp": {
            "stoppedTurnId": "turn:prior",
            "requestedBy": "user",
            "requests": 1,
            "wallClockMs": 1000
        }
    });

    let first = rpc_start_turn(&harness, &identity, "submission:rpc-idempotent", &payload)
        .expect("first start")
        .expect("first start returns turn");
    wait_for_turn(&harness, &first).await;
    let events_before = harness
        .store()
        .read_all_events("session:fields", "branch:main")
        .expect("events")
        .len();
    let grants_before = harness.budget_top_ups().len();

    let replay = rpc_start_turn(&harness, &identity, "submission:rpc-idempotent", &payload)
        .expect("completed duplicate replays");
    assert_eq!(replay, None, "a completed duplicate is not running");
    let dedup = DedupKey::from_identity(&identity, "submission:rpc-idempotent");
    let intent = harness
        .store()
        .admission(&dedup)
        .unwrap()
        .unwrap()
        .admitted_event_id
        .unwrap();
    assert_eq!(
        harness
            .store()
            .event_by_id(&intent)
            .unwrap()
            .unwrap()
            .identity
            .turn_id
            .as_deref(),
        Some(first.as_str())
    );
    assert_eq!(
        harness
            .store()
            .read_all_events("session:fields", "branch:main")
            .expect("events")
            .len(),
        events_before
    );
    assert_eq!(harness.budget_top_ups().len(), grants_before);
    assert!(target.is_file());
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread")]
async fn accepted_unadmitted_duplicate_can_still_start_once() {
    let root = temp_root("rpc-idempotent-unadmitted");
    let target = root.join("workspace").join("once.txt");
    let config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({"path": display(&target), "content": "one"}),
            delay_ms: Some(300),
        }]),
        ScriptedTurn::text("done"),
    ])));
    let harness = Harness::open(config)
        .expect("harness opens")
        .with_workflow(ApprovalPolicy::Allow)
        .with_provider(provider);
    let identity = identity(&harness);
    let active = rpc_start_turn(
        &harness,
        &identity,
        "submission:active",
        &json!({"text": "active"}),
    )
    .expect("active start")
    .expect("active turn");
    let payload = json!({"text": "write once"});
    let receipt =
        match Backend::accept(&harness, &identity, "submission:unadmitted", &payload, None)
            .expect("accept")
        {
            pet_kernel::AcceptOutcome::New(receipt) => receipt,
            outcome => panic!("expected new acceptance, got {outcome:?}"),
        };
    assert!(harness
        .store()
        .admission(&DedupKey::from_identity(&identity, "submission:unadmitted"))
        .expect("admission")
        .unwrap()
        .admitted_event_id
        .is_none());

    let blocked = Backend::start_turn(
        &harness,
        &identity,
        &receipt,
        "submission:unadmitted",
        &payload,
    )
    .expect_err("the active branch temporarily prevents admission");
    assert!(blocked.message.contains("already running"), "{blocked:?}");
    assert!(harness
        .store()
        .admission(&DedupKey::from_identity(&identity, "submission:unadmitted"))
        .expect("admission")
        .unwrap()
        .admitted_event_id
        .is_none());
    wait_for_turn(&harness, &active).await;
    let first = Backend::start_turn(
        &harness,
        &identity,
        &receipt,
        "submission:unadmitted",
        &payload,
    )
    .expect("accepted but unadmitted retry starts")
    .expect("turn id");
    wait_for_turn(&harness, &first).await;
    let events_before = harness
        .store()
        .read_all_events("session:fields", "branch:main")
        .expect("events")
        .len();
    let replay = Backend::start_turn(
        &harness,
        &identity,
        &receipt,
        "submission:unadmitted",
        &payload,
    )
    .expect("completed duplicate replays");
    assert_eq!(replay, None, "the admitted retry has already finished");
    assert_eq!(
        harness
            .store()
            .read_all_events("session:fields", "branch:main")
            .expect("events")
            .len(),
        events_before
    );
    assert_eq!(
        harness
            .store()
            .read_all_events("session:fields", "branch:main")
            .expect("events")
            .len(),
        events_before
    );
    assert!(target.is_file());
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread")]
async fn run_once_duplicate_does_not_repeat_provider_or_tool_effects_and_conflict_is_inert() {
    let root = temp_root("run-once-idempotent");
    let target = root.join("workspace").join("once.txt");
    let harness = harness(&root, &target);
    let identity = identity(&harness);
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({"path": display(&target), "content": "one"}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("second execution"),
    ])));
    let harness = harness.with_provider(provider.clone());
    let payload = json!({"text": "write once"});
    harness
        .run_once(
            identity.clone().with_turn("turn:first"),
            "submission:run-once",
            &payload,
            control(),
        )
        .await
        .expect("first turn");
    let calls_before = provider.call_count();
    let events_before = harness
        .store()
        .read_all_events("session:fields", "branch:main")
        .expect("events")
        .len();
    let replay = harness
        .run_once(
            identity.clone().with_turn("turn:second"),
            "submission:run-once",
            &payload,
            control(),
        )
        .await
        .expect_err("completed synchronous duplicate is not re-executed");
    assert!(replay.contains("already completed"), "{replay}");
    assert_eq!(provider.call_count(), calls_before);
    assert_eq!(
        harness
            .store()
            .read_all_events("session:fields", "branch:main")
            .expect("events")
            .len(),
        events_before
    );
    assert_eq!(
        std::fs::read_to_string(&target).expect("written file"),
        "one"
    );

    let conflict = harness
        .run_once(
            identity.clone().with_turn("turn:conflict"),
            "submission:run-once",
            &json!({"text": "different payload"}),
            control(),
        )
        .await
        .expect_err("different payload conflicts");
    assert!(conflict.contains("submission_conflict"), "{conflict}");
    assert_eq!(provider.call_count(), calls_before);
    assert_eq!(
        harness
            .store()
            .read_all_events("session:fields", "branch:main")
            .expect("events")
            .len(),
        events_before
    );
    assert_eq!(
        std::fs::read_to_string(&target).expect("written file"),
        "one"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread")]
async fn rpc_start_turn_applies_plan_mode_before_running_tools() {
    let root = temp_root("rpc-plan-on");
    let target = root.join("workspace").join("rpc-plan.txt");
    let harness = harness(&root, &target);
    let identity = identity(&harness);
    let payload = json!({"text": "only plan", "planMode": true});

    let turn_id = rpc_start_turn(&harness, &identity, "submission:rpc-plan-on", &payload)
        .expect("plan-mode submission is accepted")
        .expect("the RPC backend names its turn");
    wait_for_turn(&harness, &turn_id).await;
    assert!(
        !target.exists(),
        "RPC start_turn ignored planMode and allowed a write"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread")]
async fn rpc_start_turn_rejects_null_without_changing_the_plan_statement() {
    let root = temp_root("rpc-null-plan");
    let target = root.join("workspace").join("rpc-plan.txt");
    let harness = harness(&root, &target);
    let identity = identity(&harness);
    let first_turn = rpc_start_turn(
        &harness,
        &identity,
        "submission:rpc-plan-on",
        &json!({
            "text": "only plan",
            "planMode": true
        }),
    )
    .expect("plan-mode submission is accepted")
    .expect("the RPC backend names its turn");
    wait_for_turn(&harness, &first_turn).await;

    let error = rpc_start_turn(
        &harness,
        &identity,
        "submission:rpc-plan-null",
        &json!({"text": "still only planning", "planMode": null}),
    )
    .expect_err("null planMode must be refused");
    assert!(error.message.contains("planMode"), "{error:?}");

    let follow_up = rpc_start_turn(
        &harness,
        &identity,
        "submission:rpc-plan-still-on",
        &json!({
            "text": "still planning",
            "planMode": true
        }),
    )
    .expect("valid plan mode remains usable")
    .expect("the RPC backend names its turn");
    wait_for_turn(&harness, &follow_up).await;
    assert!(
        !target.exists(),
        "the rejected null declaration changed the active plan statement"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_null_plan_mode_is_refused_without_clearing_the_existing_statement() {
    let root = temp_root("null-plan");
    let target = root.join("workspace").join("plan.txt");
    let harness = harness(&root, &target);
    let identity = identity(&harness);

    harness
        .run_once(
            identity.clone().with_turn("turn:plan-on"),
            "submission:plan-on",
            &json!({"text": "only plan", "planMode": true}),
            control(),
        )
        .await
        .expect("a boolean plan declaration is valid");
    let error = harness
        .run_once(
            identity.clone().with_turn("turn:plan-null"),
            "submission:plan-null",
            &json!({"text": "still only planning", "planMode": null}),
            control(),
        )
        .await
        .expect_err("null is not an absent planMode declaration");
    assert!(error.contains("planMode"), "{error}");

    // The invalid submission must not have switched plan mode off.
    harness
        .run_once(
            identity.clone().with_turn("turn:plan-still-on"),
            "submission:plan-still-on",
            &json!({"text": "still planning", "planMode": true}),
            control(),
        )
        .await
        .expect("the valid plan statement still runs");
    assert!(
        !target.exists(),
        "null cleared plan mode and allowed a write: {target:?}"
    );
    harness
        .run_once(
            identity.with_turn("turn:plan-off"),
            "submission:plan-off",
            &json!({"text": "planning is explicitly finished", "planMode": false}),
            control(),
        )
        .await
        .expect("an explicit false closes plan mode");
    assert!(
        target.is_file(),
        "an explicit false did not reopen the write path"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_rejected_source_declaration_cannot_change_the_plan_statement() {
    let root = temp_root("rejected-source-plan");
    let target = root.join("workspace").join("plan.txt");
    let harness = harness(&root, &target);
    let identity = identity(&harness);
    harness
        .run_once(
            identity.clone().with_turn("turn:plan-on"),
            "submission:plan-on",
            &json!({"text": "plan first", "planMode": true}),
            control(),
        )
        .await
        .expect("plan mode starts");
    harness
        .run_once(
            identity.clone().with_turn("turn:bad-source"),
            "submission:bad-source",
            &json!({"text": "reject this", "planMode": false, "sourceKind": "invalid"}),
            control(),
        )
        .await
        .expect_err("the invalid source is refused");
    harness
        .run_once(
            identity.clone().with_turn("turn:still-planning"),
            "submission:still-planning",
            &json!({"text": "still planning", "planMode": true}),
            control(),
        )
        .await
        .expect("the valid plan statement still runs");
    assert!(
        !target.exists(),
        "a rejected source changed plan mode and allowed a write"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread")]
async fn an_absent_plan_declaration_reopens_the_write_path() {
    let root = temp_root("absent-plan");
    let target = root.join("workspace").join("plan.txt");
    let harness = harness(&root, &target);
    let identity = identity(&harness);
    harness
        .run_once(
            identity.clone().with_turn("turn:plan-on"),
            "submission:plan-on",
            &json!({"text": "plan first", "planMode": true}),
            control(),
        )
        .await
        .expect("plan mode starts");
    harness
        .run_once(
            identity.with_turn("turn:no-plan-declaration"),
            "submission:no-plan-declaration",
            &json!({"text": "a client that does not declare plan mode"}),
            control(),
        )
        .await
        .expect("an absent declaration uses the documented default");
    assert!(
        target.is_file(),
        "an absent plan declaration must not leave the old statement in force"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread")]
async fn rpc_rejects_invalid_submission_fields_before_recording_acceptance() {
    let root = temp_root("rpc-invalid-fields");
    let target = root.join("workspace").join("plan.txt");
    let harness = harness(&root, &target);
    let identity = identity(&harness);

    let baseline = match Backend::accept(
        &harness,
        &identity,
        "submission:baseline",
        &json!({"text": "baseline"}),
        None,
    )
    .expect("baseline acceptance")
    {
        pet_kernel::AcceptOutcome::New(receipt) => receipt.accepted_sequence,
        outcome => panic!("expected new baseline acceptance, got {outcome:?}"),
    };

    let invalid_payloads = [
        ("context", json!({"version": 7})),
        ("attachments", json!([{"kind": "unknown"}])),
        ("verification", json!({"kind": "unknown"})),
        ("budgetTopUp", json!({"requestedBy": "user"})),
        ("intentKind", json!("invalid")),
        ("sourceKind", json!("invalid")),
        ("planMode", json!("invalid")),
    ];
    for (index, (field, value)) in invalid_payloads.into_iter().enumerate() {
        let payload = json!({"text": "invalid declaration", field: value});
        let error = rpc_start_turn(
            &harness,
            &identity,
            &format!("submission:invalid-{index}"),
            &payload,
        )
        .expect_err("invalid field must be rejected");
        assert!(error.message.contains(field), "{field}: {error:?}");

        let accepted = match Backend::accept(
            &harness,
            &identity,
            &format!("submission:valid-after-{index}"),
            &json!({"text": "valid"}),
            None,
        )
        .expect("valid submission is accepted")
        {
            pet_kernel::AcceptOutcome::New(receipt) => receipt.accepted_sequence,
            outcome => panic!("expected a new acceptance, got {outcome:?}"),
        };
        assert_eq!(
            accepted,
            baseline + index as u64 + 1,
            "{field} rejection must not leave an accepted receipt"
        );
    }
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread")]
async fn malformed_intent_and_source_declarations_are_rejected() {
    let root = temp_root("bad-declarations");
    let target = root.join("workspace").join("unexpected.txt");
    let harness = harness(&root, &target);
    let identity = identity(&harness);
    for (index, (field, value)) in [
        ("intentKind", json!("not-a-real-intent")),
        ("intentKind", Value::Null),
        ("intentKind", json!(1)),
        ("sourceKind", json!("not-a-real-source")),
        ("sourceKind", Value::Null),
        ("sourceKind", json!(1)),
    ]
    .into_iter()
    .enumerate()
    {
        let payload = json!({"text": "this declaration must not be reinterpreted", field: value});
        let error = harness
            .run_once(
                identity.clone().with_turn(&format!("turn:bad-{index}")),
                &format!("submission:bad-{index}"),
                &payload,
                control(),
            )
            .await
            .expect_err("an unknown type or enum value must be refused");
        assert!(error.contains(field), "{field} was not named in {error}");
    }
    assert!(
        !target.exists(),
        "an invalid declaration reached the tool path"
    );
    let _ = std::fs::remove_dir_all(&root);
}
