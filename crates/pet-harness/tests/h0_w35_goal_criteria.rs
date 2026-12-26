use pet_harness::goals::{
    AcceptanceSpec, Evidence, GoalBudget, GoalDecision, GoalRecord, GoalService, GoalStatus,
    Independence, TurnObservation,
};
use pet_kernel::Identity;
use serde_json::{json, Value};

fn criterion(kind: &str, evidence: Value) -> Value {
    json!({"id":kind,"statement":format!("{kind} criterion"),"required":true,"kind":kind,
        "evidence":evidence,"independence":if kind == "manual" {"user_attested"} else {"machine"}})
}
fn record(criteria: Vec<Value>) -> GoalRecord {
    GoalRecord::create(
        "goal:w35",
        "deliver report",
        "workspace:w35",
        "config:w35",
        serde_json::from_value::<AcceptanceSpec>(json!({"mode":"all","criteria":criteria}))
            .unwrap(),
        GoalBudget::default(),
        true,
    )
    .unwrap()
}
fn turn(id: &str) -> TurnObservation {
    TurnObservation {
        turn_id: id.into(),
        attempt: 1,
        workspace_digest: "workspace".into(),
        content_digest: "workspace".into(),
        action_digest: "action".into(),
        artifact_digest: "artifact".into(),
        new_facts_digest: "facts".into(),
        work_requests: 1,
        active_ms: 1,
        waiting_user: false,
        blocked: false,
        model_done: true,
        evidence: vec![],
    }
}
fn setup(label: &str) -> (std::path::PathBuf, pet_store::Store, Identity) {
    static SEQUENCE: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "w35-{label}-{}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis(),
        SEQUENCE.fetch_add(1, std::sync::atomic::Ordering::Relaxed)
    ));
    std::fs::create_dir_all(root.join("workspace")).unwrap();
    let store = pet_store::Store::open(pet_store::StoreOptions::new(
        root.join("store"),
        "profile:w35",
        "instance:w35",
        1,
    ))
    .unwrap();
    let identity = Identity::new(
        "profile:w35",
        "instance:w35",
        1,
        "backend:local-harness",
        "session:w35",
        "branch:w35",
    )
    .with_turn("turn:w35");
    (root, store, identity)
}
#[test]
fn a_persons_attestation_is_completion_and_never_machine_verification() {
    let mut goal = record(vec![criterion("manual", json!({}))]);
    let mut observation = turn("turn:w35");
    observation.evidence.push(Evidence {
        criterion_id: "manual".into(),
        goal_revision: 1,
        workspace_digest: "workspace".into(),
        attempt: 1,
        evidence_ref: "user:accepted".into(),
        independence: Independence::UserAttested,
        passed: true,
        proof_source: None,
    });
    goal.finish_turn(observation).unwrap();
    assert_eq!(
        goal.status,
        GoalStatus::Completed,
        "the manual criterion's own proof is a person's attestation: {}",
        goal.next_action
    );
    assert_eq!(goal.last_decision, GoalDecision::Complete);
    assert!(
        goal.next_action.contains("user_attested")
            && goal.next_action.contains("not machine-verified"),
        "the completion states which proof was a person's word: {}",
        goal.next_action
    );
    assert!(
        goal.covered_on_resume(std::path::Path::new("workspace"), "workspace"),
        "the record carries the proof it needed"
    );
    assert_eq!(
        goal.evidence[0].independence,
        Independence::UserAttested,
        "completion does not relabel the proof as machine-verified"
    );
}
#[tokio::test]
async fn dedicated_criteria_have_visible_specific_results() {
    for kind in ["artifact", "rubric", "manual"] {
        let (root, store, identity) = setup(kind);
        let evidence = match kind {
            "artifact" => json!({"path":"report.txt","expect":{"exists":true}}),
            "rubric" => {
                json!({"rubricRef":"rubric:one","judgeRef":"judge:independent","rubricSha":pet_kernel::canonical::sha256_digest(b"rubric")})
            }
            _ => json!({}),
        };
        let service = GoalService::new(store.clone());
        service
            .save(record(vec![criterion(kind, evidence)]), None, "create")
            .unwrap();
        let result = service
            .evaluate_turn(
                "goal:w35",
                turn("turn:w35"),
                &root.join("workspace"),
                &identity,
            )
            .await
            .unwrap();
        let detail: Value =
            serde_json::from_slice(&store.get_blob(&result.evidence[0].evidence_ref).unwrap())
                .unwrap();
        assert_ne!(detail["status"], "unsupported", "{kind}: {detail}");
        assert!(
            detail["reason"]
                .as_str()
                .is_some_and(|reason| !reason.is_empty()),
            "{detail}"
        );
    }
}
#[test]
fn rubric_requires_each_pin_and_names_the_missing_field() {
    for field in ["rubricRef", "judgeRef", "rubricSha"] {
        let mut spec = json!({"rubricRef":"rubric:one","judgeRef":"judge:independent","rubricSha":pet_kernel::canonical::sha256_digest(b"rubric")});
        spec.as_object_mut().unwrap().remove(field);
        let acceptance: AcceptanceSpec =
            serde_json::from_value(json!({"mode":"all","criteria":[criterion("rubric",spec)]}))
                .unwrap();
        let error = acceptance.validate().unwrap_err();
        assert!(error.contains(field), "missing {field}: {error}");
    }
}

struct ProcessJudge;
impl pet_harness::goals::service::RubricJudge for ProcessJudge {
    fn judge<'a>(
        &'a self,
        _criterion: &'a pet_harness::goals::Criterion,
        _rubric: &'a [u8],
        mut context: pet_kernel::VerifyContext,
    ) -> pet_kernel::BoxFut<'a, Result<pet_kernel::VerificationOutcome, String>> {
        use pet_kernel::Verifier;
        Box::pin(async move {
            context.spec.command = if cfg!(windows) {
                vec![
                    "C:/Windows/System32/cmd.exe".into(),
                    "/D".into(),
                    "/C".into(),
                    "exit 0".into(),
                ]
            } else {
                vec!["/bin/sh".into(), "-c".into(), "exit 0".into()]
            };
            pet_loop::ProcessVerifier::new().verify(context).await
        })
    }
}
#[tokio::test]
async fn pinned_independent_judge_advances_but_never_overrides_a_red_check() {
    for check_red in [false, true] {
        let (root, store, identity) = setup(if check_red {
            "judge-red"
        } else {
            "judge-green"
        });
        let rubric = store.put_blob(b"rubric").unwrap();
        let mut criteria = vec![criterion(
            "rubric",
            json!({"rubricRef":rubric.digest,"judgeRef":"judge:process","rubricSha":rubric.digest}),
        )];
        if check_red {
            let command = if cfg!(windows) {
                json!(["C:/Windows/System32/cmd.exe", "/D", "/C", "exit 7"])
            } else {
                json!(["/bin/sh", "-c", "exit 7"])
            };
            let mut check = criterion(
                "check",
                json!({"command":command,"cwd":".","timeoutMs":5000,"maxOutputBytes":4096,"expectedExit":0}),
            );
            check["required"] = json!(false);
            criteria.push(check);
        }
        let service = GoalService::new(store.clone())
            .with_rubric_judge("judge:process".into(), std::sync::Arc::new(ProcessJudge));
        service.save(record(criteria), None, "create").unwrap();
        let result = service
            .evaluate_turn(
                "goal:w35",
                turn("turn:w35"),
                &root.join("workspace"),
                &identity,
            )
            .await
            .unwrap();
        assert!(result.evidence[0].passed);
        assert_eq!(result.status == GoalStatus::Completed, !check_red);
        if check_red {
            assert!(!result.covered_on_resume(
                std::path::Path::new("workspace"),
                &result.evidence[0].workspace_digest
            ));
        }
    }
}
#[test]
fn a_persons_attestation_completes_the_goal_and_stays_user_attested() {
    let (root, store, _identity) = setup("attest");
    let service = GoalService::new(store.clone());
    service
        .save(record(vec![criterion("manual", json!({}))]), None, "create")
        .unwrap();
    let version = service.read("goal:w35").unwrap().unwrap().0;
    let result = service
        .attest_manual("goal:w35", version, "manual", "workspace", 1, "user-accept")
        .unwrap();
    assert_eq!(
        result.status,
        GoalStatus::Completed,
        "a manual criterion is covered by a person's attestation: {}",
        result.next_action
    );
    assert_eq!(result.last_decision, GoalDecision::Complete);
    assert_eq!(result.evidence[0].independence, Independence::UserAttested);
    assert!(result.evidence[0].passed);
    assert!(
        result.covered_on_resume(std::path::Path::new("workspace"), "workspace"),
        "the record now carries the proof it needed"
    );
    assert!(
        result.next_action.contains("user_attested"),
        "the completion names the source of the proof: {}",
        result.next_action
    );
    assert!(
        !result.next_action.contains("verified completion"),
        "a person's word is never written as a verified completion: {}",
        result.next_action
    );
    let detail: Value =
        serde_json::from_slice(&store.get_blob(&result.evidence[0].evidence_ref).unwrap()).unwrap();
    assert_eq!(detail["status"], "user_attested");
    assert!(root.exists());
}

/// The wire has one acceptance mode, and the type that reads it agrees with the contract.
///
/// `contracts/ipc.schema.json` declares `"enum": ["all"]`; a value the engine cannot honour is
/// not a value a client may send, so it does not parse either.
#[test]
fn acceptance_mode_has_one_value_the_engine_and_the_contract_both_state() {
    let with = |mode: &str| {
        serde_json::from_value::<AcceptanceSpec>(
            json!({"mode": mode, "criteria": [criterion("manual", json!({}))]}),
        )
    };
    assert!(
        with("any").is_err(),
        "`any` is not declared and must not parse"
    );
    assert!(with("all").is_ok());
}
#[tokio::test]
async fn only_this_turns_real_write_can_supply_artifact_evidence() {
    use pet_kernel::{AcceptOutcome, CancelToken, DedupKey};
    use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
    use std::sync::Arc;
    let (root, store, identity) = setup("artifact");
    let workspace = root.join("workspace");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".into(),
            arguments: json!({"path":pet_kernel::paths::display_path(&workspace.join("report.txt")),"content":"fresh report"}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("DONE"),
    ])));
    let loop_config = pet_loop::LoopConfig {
        provider_id: provider.script().provider_id.clone(),
        model_id: provider.script().model_id.clone(),
        mode: pet_kernel::PermissionMode::Interactive,
        interactive: true,
        ui_available: true,
        ..Default::default()
    };
    let runner = pet_loop::TurnRunner::new(
        store.clone(),
        provider,
        pet_tools::registry(&workspace),
        pet_permission::PolicyConfig::for_workspace(
            &pet_kernel::paths::display_path(&workspace),
            1,
        ),
        Arc::new(pet_loop::ProcessVerifier::new()),
        loop_config,
    );
    let key = DedupKey::from_identity(&identity, "submission:w35");
    let receipt = match store
        .accept_submission(&key, &json!({"text":"write report"}), "receipt:w35", None)
        .unwrap()
    {
        AcceptOutcome::New(receipt) => receipt,
        _ => panic!("new receipt"),
    };
    runner
        .run_turn(
            pet_loop::TurnRequest {
                identity: identity.clone(),
                submission_id: "submission:w35".into(),
                payload_digest: receipt.payload_digest.clone(),
                receipt,
                intent_kind: pet_kernel::IntentKind::UserMessage,
                source_kind: None,
                host_system: None,
                content: "write report".into(),
                attachments: vec![],
                verification: None,
            },
            pet_loop::TurnControl {
                cancel: CancelToken::new(),
                display: Arc::new(pet_loop::NullDisplay),
                approvals: Arc::new(pet_loop::ScriptedBroker::new(
                    pet_loop::ApprovalDecision::Allow,
                )),
                steering: Arc::new(pet_loop::SharedSteering::new()),
            },
        )
        .await
        .unwrap();
    assert_eq!(
        std::fs::read_to_string(workspace.join("report.txt")).unwrap(),
        "fresh report"
    );
    let service = GoalService::new(store.clone()).with_artifact_verifier(
        pet_loop::ArtifactVerifier::with_exe(env!("CARGO_BIN_EXE_pet-harness")),
    );
    service.save(record(vec![criterion("artifact",json!({"path":"report.txt","expect":{"exists":true,"sizeMin":1,"sha256":pet_kernel::canonical::sha256_digest(b"fresh report")}}))]),None,"create").unwrap();
    let fresh = service
        .evaluate_turn("goal:w35", turn("turn:w35"), &workspace, &identity)
        .await
        .unwrap();
    assert_eq!(
        fresh.status,
        GoalStatus::Completed,
        "{}",
        String::from_utf8_lossy(&store.get_blob(&fresh.evidence[0].evidence_ref).unwrap())
    );
    let (version, mut reopened) = service.read("goal:w35").unwrap().unwrap();
    reopened.status = GoalStatus::Active;
    service.save(reopened, Some(version), "reopen").unwrap();
    let mut next = turn("turn:later");
    next.attempt = 2;
    let stale = service
        .evaluate_turn(
            "goal:w35",
            next,
            &workspace,
            &identity.with_turn("turn:later"),
        )
        .await
        .unwrap();
    assert_ne!(stale.status, GoalStatus::Completed);
    assert!(!stale.evidence[0].passed);
    let detail: Value =
        serde_json::from_slice(&store.get_blob(&stale.evidence[0].evidence_ref).unwrap()).unwrap();
    assert!(detail["reason"].as_str().unwrap().contains("no fresh"));
}

// ---------------------------------------------------------------------------
// W40: `exec.run` as artifact evidence
// ---------------------------------------------------------------------------
//
// `evaluate_artifact` can only stand on a durable per-file digest: `fs.write` records the
// bytes it wrote through `outputRef`, and `doc.replace` records `revisionAfter`. `exec.run`
// records neither — its attribution is the `workspaceChanges` block in
// `ToolExecution::details`. These tests pin where that block does and does not travel, and
// what an artifact criterion says when only an execution can have produced the file.

/// One execution that leaves a file behind, using the shell every host has: `cmd /c` writes
/// through its own redirection, `sh -c` through the same syntax. No language runtime is
/// assumed, so this file does not inherit `exec_tier.rs`'s python/node requirement.
fn exec_that_writes_a_file() -> (String, Value) {
    if cfg!(windows) {
        (
            "cmd".to_string(),
            json!(["/c", "echo exec-made> exec-made.txt"]),
        )
    } else {
        (
            "sh".to_string(),
            json!(["-c", "echo exec-made > exec-made.txt"]),
        )
    }
}

/// Runs one turn in which the scripted model makes exactly `calls`, then answers.
///
/// The tier is `host-auto` because a shell redirection is an opaque construct and only that
/// tier answers the ask (`pet-permission`'s `OPAQUE_ASK_RULE`); nothing here is about the
/// tier, and an approval that stops the execution would make every assertion vacuous.
async fn run_calls(
    label: &str,
    calls: impl FnOnce(&std::path::Path) -> Vec<(String, Value)>,
) -> (
    std::path::PathBuf,
    pet_store::Store,
    Identity,
    std::path::PathBuf,
) {
    use pet_kernel::{AcceptOutcome, CancelToken, DedupKey};
    use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
    use std::sync::Arc;
    let (root, store, identity) = setup(label);
    let workspace = root.join("workspace");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(
            calls(&workspace)
                .into_iter()
                .map(|(name, arguments)| ScriptedToolCall {
                    name,
                    arguments,
                    delay_ms: None,
                })
                .collect(),
        ),
        ScriptedTurn::text("DONE"),
    ])));
    let loop_config = pet_loop::LoopConfig {
        provider_id: provider.script().provider_id.clone(),
        model_id: provider.script().model_id.clone(),
        interactive: false,
        ui_available: false,
        mode: pet_kernel::PermissionMode::Yolo,
        ..Default::default()
    };
    let mut policy = pet_permission::PolicyConfig::for_workspace(
        &pet_kernel::paths::display_path(&workspace),
        1,
    )
    .journal_root(&pet_kernel::paths::display_path(&root.join("store")));
    policy
        .declare_exec_tier(Some(pet_permission::ExecTier::HostAuto), false)
        .expect("one tier, no contradiction");
    let runner = pet_loop::TurnRunner::new(
        store.clone(),
        provider,
        pet_tools::registry(&workspace),
        policy,
        Arc::new(pet_loop::ProcessVerifier::new()),
        loop_config,
    );
    let key = DedupKey::from_identity(&identity, "submission:w40");
    let receipt = match store
        .accept_submission(&key, &json!({"text":"run it"}), "receipt:w40", None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
    };
    runner
        .run_turn(
            pet_loop::TurnRequest {
                identity: identity.clone(),
                submission_id: "submission:w40".into(),
                payload_digest: receipt.payload_digest.clone(),
                receipt,
                intent_kind: pet_kernel::IntentKind::UserMessage,
                source_kind: None,
                host_system: None,
                content: "run it".into(),
                attachments: vec![],
                verification: None,
            },
            pet_loop::TurnControl {
                cancel: CancelToken::new(),
                display: Arc::new(pet_loop::NullDisplay),
                approvals: Arc::new(pet_loop::ScriptedBroker::new(
                    pet_loop::ApprovalDecision::Allow,
                )),
                steering: Arc::new(pet_loop::SharedSteering::new()),
            },
        )
        .await
        .expect("the turn runs to a terminal");
    (root, store, identity, workspace)
}

fn durable_payloads(store: &pet_store::Store, category: pet_kernel::Category) -> Vec<Value> {
    store
        .read_all_events("session:w35", "branch:w35")
        .expect("read events")
        .iter()
        .filter(|event| event.category == category)
        .map(|event| event.payload.clone())
        .collect()
}

/// The `tool_result` of the first `exec.run` call this turn recorded, together with the
/// operation id the call named.
fn exec_result(store: &pet_store::Store) -> (String, Value) {
    let operation = durable_payloads(store, pet_kernel::Category::ToolCall)
        .into_iter()
        .find(|payload| payload["toolName"] == "exec.run")
        .and_then(|payload| payload["operationId"].as_str().map(str::to_string))
        .expect("the fixture must have recorded the execution");
    let result = durable_payloads(store, pet_kernel::Category::ToolResult)
        .into_iter()
        .find(|payload| payload["operationId"] == operation.as_str())
        .expect("every call is closed by a result");
    (operation, result)
}

/// A file an execution produced is not refused merely because an unrelated `exec.run` also
/// ran in the same turn: `fs.write`'s `outputRef` is a durable digest of exactly this path,
/// and the presence of a second tool that records no per-file digest cannot take it away.
#[tokio::test]
async fn an_exec_run_beside_a_durable_write_does_not_poison_the_artifact() {
    let (program, args) = exec_that_writes_a_file();
    let (root, store, identity, workspace) = run_calls("exec-beside-write", move |workspace| {
        vec![
            (
                "fs.write".to_string(),
                json!({"path":pet_kernel::paths::display_path(&workspace.join("report.txt")),"content":"fresh report"}),
            ),
            (
                "exec.run".to_string(),
                json!({"program":program,"args":args}),
            ),
        ]
    })
    .await;
    assert_eq!(
        std::fs::read_to_string(workspace.join("report.txt")).unwrap(),
        "fresh report",
        "the write must really have landed, or this test proves nothing"
    );
    assert!(
        workspace.join("exec-made.txt").exists(),
        "the execution must really have run for the refusal to be about it"
    );
    let (_operation, result) = exec_result(&store);
    assert_eq!(result["outcome"], "succeeded", "{result}");
    let service = GoalService::new(store.clone()).with_artifact_verifier(
        pet_loop::ArtifactVerifier::with_exe(env!("CARGO_BIN_EXE_pet-harness")),
    );
    service
        .save(
            record(vec![criterion(
                "artifact",
                json!({"path":"report.txt","expect":{"exists":true,"sizeMin":1,"sha256":pet_kernel::canonical::sha256_digest(b"fresh report")}}),
            )]),
            None,
            "create",
        )
        .unwrap();
    let fresh = service
        .evaluate_turn("goal:w35", turn("turn:w35"), &workspace, &identity)
        .await
        .unwrap();
    let detail: Value =
        serde_json::from_slice(&store.get_blob(&fresh.evidence[0].evidence_ref).unwrap()).unwrap();
    assert_eq!(
        fresh.status,
        GoalStatus::Completed,
        "a durable write of this path landed in this turn: {detail}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// What the durable record of an execution actually holds.
///
/// W41 phase 1 made the per-file summary durable: the result payload carries a bounded
/// `artifacts` block, folded by the loop out of the same `workspaceChanges` it already read
/// from the tool's `details`. A reader of the record alone can now name the file an
/// execution wrote and the digest it left — without a second scan of the tree.
///
/// This test pins the record only. What `evaluate_artifact` does with the fact is a later
/// step: the criterion still refuses an execution-only artifact until that branch is
/// changed, which is `artifact_criterion_says_which_durable_fact_exec_run_lacks` below.
#[tokio::test]
async fn exec_run_records_a_durable_per_file_summary() {
    let (program, args) = exec_that_writes_a_file();
    let (root, store, _identity, workspace) = run_calls("exec-durable-shape", move |_workspace| {
        vec![(
            "exec.run".to_string(),
            json!({"program":program,"args":args}),
        )]
    })
    .await;
    let produced = workspace.join("exec-made.txt");
    assert!(
        produced.exists(),
        "the execution must really have produced the file, or there is nothing to look for"
    );
    let produced_bytes = std::fs::read(&produced).unwrap();
    let produced_digest = pet_kernel::canonical::sha256_digest(&produced_bytes);
    let (_operation, result) = exec_result(&store);
    assert_eq!(result["outcome"], "succeeded", "{result}");
    let summary = &result["artifacts"];
    assert_eq!(
        summary["version"], "pet-tool-artifacts-v1",
        "the durable summary is a versioned block: {result}"
    );
    assert_eq!(
        summary["complete"], true,
        "both scans reached the end of the tree, so the lists are the whole difference: \
         {result}"
    );
    assert_eq!(
        summary["root"],
        pet_kernel::paths::display_path(&workspace),
        "the summary names the tree it is about: {result}"
    );
    let entry = summary["added"]
        .as_array()
        .expect("the block always carries its three lists")
        .iter()
        .find(|entry| entry["path"] == pet_kernel::paths::display_path(&produced).as_str())
        .unwrap_or_else(|| {
            panic!("the produced file is not in the execution's durable summary: {result}")
        });
    assert_eq!(
        entry["sha256"],
        produced_digest.as_str(),
        "the summary states the digest of the bytes the execution left: {result}"
    );
    assert_eq!(
        entry["bytes"],
        serde_json::json!(produced_bytes.len() as u64),
        "and their size, so a reader can tell a stub from a report: {result}"
    );
    // The bounded projection is not a second copy of the tool's internal shape: the block
    // stays under its own key and the execution's `details` never travel.
    assert!(
        result.get("workspaceChanges").is_none(),
        "the durable result payload has no attribution block: {result}"
    );
    assert!(
        result.get("details").is_none(),
        "the tool's structured details are not part of the result payload: {result}"
    );
    // And the recorded output is still the command's own envelope — the digest lives in the
    // payload, not duplicated into the blob.
    let reference = result["outputRef"]["digest"]
        .as_str()
        .expect("a succeeded execution records its output");
    let recorded = String::from_utf8(store.get_blob(reference).unwrap()).unwrap();
    assert!(
        !recorded.contains("workspaceChanges"),
        "the recorded output is the command's envelope, not the change set: {recorded}"
    );
    assert!(
        !recorded.contains(&produced_digest),
        "the blob is not a second copy of the summary: {recorded}"
    );
    assert_eq!(
        pet_kernel::canonical::sha256_digest(&std::fs::read(&produced).unwrap()),
        produced_digest
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// The criterion now reads the fact W41 phase 1 made durable.
///
/// `exec.run`'s result payload carries `artifacts`: the execution's own before/after scan,
/// per file, with the digest each file was left with. A file only an execution produced is
/// therefore checkable — the digest comes from that record and the independent artifact
/// checker re-reads the bytes afterwards, so the record is a claim under check, not a
/// verdict. `expect.sha256` is part of the fixture on purpose: the criterion must be able
/// to tell this file's bytes from any other's, which the command's stdout cannot.
#[tokio::test]
async fn exec_produced_file_passes_on_the_durable_per_file_summary() {
    let (program, args) = exec_that_writes_a_file();
    let (root, store, identity, workspace) = run_calls("exec-only-pass", move |_workspace| {
        vec![(
            "exec.run".to_string(),
            json!({"program":program,"args":args}),
        )]
    })
    .await;
    let produced = workspace.join("exec-made.txt");
    let bytes = std::fs::read(&produced).expect("the execution must really have produced the file");
    let produced_digest = pet_kernel::canonical::sha256_digest(&bytes);
    let (_operation, result) = exec_result(&store);
    assert_eq!(
        result["artifacts"]["complete"], true,
        "the criterion may only stand on a block that is the whole difference: {result}"
    );
    let service = GoalService::new(store.clone()).with_artifact_verifier(
        pet_loop::ArtifactVerifier::with_exe(env!("CARGO_BIN_EXE_pet-harness")),
    );
    service
        .save(
            record(vec![criterion(
                "artifact",
                json!({"path":"exec-made.txt","expect":{"exists":true,"sizeMin":1,
                    "sha256":produced_digest}}),
            )]),
            None,
            "create",
        )
        .unwrap();
    let result = service
        .evaluate_turn("goal:w35", turn("turn:w35"), &workspace, &identity)
        .await
        .unwrap();
    let detail: Value =
        serde_json::from_slice(&store.get_blob(&result.evidence[0].evidence_ref).unwrap()).unwrap();
    assert!(
        result.evidence[0].passed,
        "a file the execution's own durable scan attributes, with the digest it left, is \
         checkable: {detail}"
    );
    assert_eq!(result.status, GoalStatus::Completed, "{detail}");
    assert_eq!(
        detail["status"], "artifact_checked",
        "the pass stands on the independent artifact checker re-reading the bytes, not on the \
         command's stdout: {detail}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// The summary supplies a digest; it does not decide the verdict. A digest the criterion did
/// not ask for fails, and the refusal is the declared-expectation one — the record does not
/// get to overrule `expect`.
#[tokio::test]
async fn the_summarys_digest_must_satisfy_the_declared_expectation() {
    let (program, args) = exec_that_writes_a_file();
    let (root, store, identity, workspace) = run_calls("exec-other-bytes", move |_workspace| {
        vec![(
            "exec.run".to_string(),
            json!({"program":program,"args":args}),
        )]
    })
    .await;
    assert!(
        workspace.join("exec-made.txt").exists(),
        "the execution must really have produced the file"
    );
    let service = GoalService::new(store.clone()).with_artifact_verifier(
        pet_loop::ArtifactVerifier::with_exe(env!("CARGO_BIN_EXE_pet-harness")),
    );
    service
        .save(
            record(vec![criterion(
                "artifact",
                json!({"path":"exec-made.txt","expect":{"exists":true,
                    "sha256":pet_kernel::canonical::sha256_digest(b"a different report")}}),
            )]),
            None,
            "create",
        )
        .unwrap();
    let result = service
        .evaluate_turn("goal:w35", turn("turn:w35"), &workspace, &identity)
        .await
        .unwrap();
    assert!(!result.evidence[0].passed);
    assert_ne!(result.status, GoalStatus::Completed);
    let detail: Value =
        serde_json::from_slice(&store.get_blob(&result.evidence[0].evidence_ref).unwrap()).unwrap();
    assert_eq!(detail["status"], "artifact_unproven", "{detail}");
    assert!(
        detail["reason"]
            .as_str()
            .unwrap_or_default()
            .contains("does not satisfy"),
        "the verdict is about the declared expectation: {detail}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// The recorded digest is a claim about the bytes the execution left, and the workspace is
/// where it is checked. Moving the file after the execution — outside any tool event — makes
/// the record stale, and a stale record is not evidence about the file in hand.
#[tokio::test]
async fn an_execution_summary_whose_bytes_moved_is_refused() {
    let (program, args) = exec_that_writes_a_file();
    let (root, store, identity, workspace) = run_calls("exec-stale-bytes", move |_workspace| {
        vec![(
            "exec.run".to_string(),
            json!({"program":program,"args":args}),
        )]
    })
    .await;
    let produced = workspace.join("exec-made.txt");
    let recorded = pet_kernel::canonical::sha256_digest(
        &std::fs::read(&produced).expect("the execution must really have produced the file"),
    );
    std::fs::write(&produced, "something else\n").unwrap();
    let service = GoalService::new(store.clone()).with_artifact_verifier(
        pet_loop::ArtifactVerifier::with_exe(env!("CARGO_BIN_EXE_pet-harness")),
    );
    service
        .save(
            record(vec![criterion(
                "artifact",
                json!({"path":"exec-made.txt","expect":{"exists":true,"sha256":recorded}}),
            )]),
            None,
            "create",
        )
        .unwrap();
    let result = service
        .evaluate_turn("goal:w35", turn("turn:w35"), &workspace, &identity)
        .await
        .unwrap();
    assert!(
        !result.evidence[0].passed,
        "the record must be checked against the bytes on disk, not believed"
    );
    let detail: Value =
        serde_json::from_slice(&store.get_blob(&result.evidence[0].evidence_ref).unwrap()).unwrap();
    assert_eq!(detail["status"], "artifact_unproven", "{detail}");
    let reason = detail["reason"].as_str().unwrap_or_default();
    assert!(
        reason.contains("disagree"),
        "the refusal must say the record and the workspace disagree: {reason}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// An execution that leaves more files behind than one record can carry is refused, and the
/// refusal quotes the loss the block was cut by — the same block states it as `dropped`, so
/// no reader has to guess why the file in hand was not good enough.
#[tokio::test]
async fn a_summary_cut_by_its_bounds_is_refused_and_counts_what_it_dropped() {
    let (program, args) = if cfg!(windows) {
        (
            "cmd".to_string(),
            json!(["/c", "for /L %i in (1,1,70) do @echo cut> f%i.txt"]),
        )
    } else {
        (
            "sh".to_string(),
            json!(["-c", "for i in $(seq 1 70); do echo cut > f$i.txt; done"]),
        )
    };
    let (root, store, identity, workspace) = run_calls("exec-truncated", move |_workspace| {
        vec![(
            "exec.run".to_string(),
            json!({"program":program,"args":args}),
        )]
    })
    .await;
    assert!(
        workspace.join("f1.txt").exists(),
        "the execution must really have produced the files"
    );
    let (_operation, result) = exec_result(&store);
    let summary = &result["artifacts"];
    assert_eq!(
        summary["complete"], false,
        "seventy additions do not fit one block, and the block must say so: {result}"
    );
    let dropped = &summary["dropped"];
    assert!(
        dropped["added"].as_u64().is_some_and(|count| count > 0),
        "a cut block counts what it lost: {result}"
    );
    assert!(
        summary["added"]
            .as_array()
            .expect("the block carries its lists")
            .iter()
            .any(|entry| entry["path"]
                == pet_kernel::paths::display_path(&workspace.join("f1.txt")).as_str()),
        "the file in hand is inside the part that fits, so the refusal is about the cut and \
         not about the file: {result}"
    );
    let service = GoalService::new(store.clone()).with_artifact_verifier(
        pet_loop::ArtifactVerifier::with_exe(env!("CARGO_BIN_EXE_pet-harness")),
    );
    service
        .save(
            record(vec![criterion(
                "artifact",
                json!({"path":"f1.txt","expect":{"exists":true,"sizeMin":1}}),
            )]),
            None,
            "create",
        )
        .unwrap();
    let result = service
        .evaluate_turn("goal:w35", turn("turn:w35"), &workspace, &identity)
        .await
        .unwrap();
    assert!(
        !result.evidence[0].passed,
        "a prefix of the difference is not the whole difference"
    );
    assert_ne!(result.status, GoalStatus::Completed);
    let detail: Value =
        serde_json::from_slice(&store.get_blob(&result.evidence[0].evidence_ref).unwrap()).unwrap();
    assert_eq!(detail["status"], "artifact_unproven", "{detail}");
    let reason = detail["reason"].as_str().unwrap_or_default();
    for list in ["added", "modified", "removed", "refused"] {
        let count = dropped[list].as_u64().expect("every list is counted");
        assert!(
            reason.contains(&format!("{list}:{count}")),
            "the refusal must quote dropped.{list} = {count}; it reads: {reason}"
        );
    }
    assert!(
        reason.contains("not artifact evidence"),
        "and it must still say stdout is not the evidence: {reason}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// What an execution's durable summary still cannot supply: a file it never attributed.
///
/// The summary is the whole difference the execution's own before/after scan measured, so a
/// path in neither `added` nor `modified` is a path this execution did not establish — and no
/// other event in the turn records a digest for it either. The refusal states what the record
/// was read for and what it is missing, instead of reading like a rule about `exec.run`.
#[tokio::test]
async fn artifact_criterion_says_which_durable_fact_exec_run_lacks() {
    let (program, args) = exec_that_writes_a_file();
    let (root, store, identity, workspace) = run_calls("exec-unattributed", move |workspace| {
        std::fs::write(workspace.join("prior.txt"), "prior report\n").unwrap();
        vec![(
            "exec.run".to_string(),
            json!({"program":program,"args":args}),
        )]
    })
    .await;
    let prior = workspace.join("prior.txt");
    assert_eq!(
        std::fs::read_to_string(&prior).unwrap(),
        "prior report\n",
        "the execution must leave the file alone, or the refusal would be about the wrong thing"
    );
    assert!(
        workspace.join("exec-made.txt").exists(),
        "the execution must really have run"
    );
    let (_operation, result) = exec_result(&store);
    assert_eq!(
        result["artifacts"]["complete"], true,
        "the refusal is about a complete record that does not name the path: {result}"
    );
    assert!(
        result["artifacts"]["added"]
            .as_array()
            .expect("the block carries its lists")
            .iter()
            .all(|entry| entry["path"] != pet_kernel::paths::display_path(&prior).as_str()),
        "the path must be absent from the whole difference, not merely from a prefix: {result}"
    );
    let service = GoalService::new(store.clone()).with_artifact_verifier(
        pet_loop::ArtifactVerifier::with_exe(env!("CARGO_BIN_EXE_pet-harness")),
    );
    service
        .save(
            record(vec![criterion(
                "artifact",
                json!({"path":"prior.txt","expect":{"exists":true,"sizeMin":1}}),
            )]),
            None,
            "create",
        )
        .unwrap();
    let result = service
        .evaluate_turn("goal:w35", turn("turn:w35"), &workspace, &identity)
        .await
        .unwrap();
    assert!(!result.evidence[0].passed);
    assert_ne!(result.status, GoalStatus::Completed);
    let detail: Value =
        serde_json::from_slice(&store.get_blob(&result.evidence[0].evidence_ref).unwrap()).unwrap();
    assert_eq!(detail["status"], "artifact_unproven", "{detail}");
    let reason = detail["reason"].as_str().unwrap_or_default();
    for named in [
        "per-file summary",
        "complete:true",
        "added",
        "modified",
        "removed",
        "in none of them",
        "not artifact evidence",
    ] {
        assert!(
            reason.contains(named),
            "the refusal must name {named:?}; it reads: {reason}"
        );
    }
    let _ = std::fs::remove_dir_all(&root);
}

/// The widening above cannot turn a stale write into a pass: when the execution overwrites
/// the very file the write produced, the criterion still stands on the digest that was
/// recorded and the independent checker re-reads the bytes, so the disagreement is found.
#[tokio::test]
async fn an_exec_run_that_overwrites_the_write_still_fails_the_artifact() {
    let (program, args) = if cfg!(windows) {
        (
            "cmd".to_string(),
            json!(["/c", "echo overwritten> report.txt"]),
        )
    } else {
        (
            "sh".to_string(),
            json!(["-c", "echo overwritten > report.txt"]),
        )
    };
    let (root, store, identity, workspace) = run_calls("exec-overwrites", move |workspace| {
        vec![
            (
                "fs.write".to_string(),
                json!({"path":pet_kernel::paths::display_path(&workspace.join("report.txt")),"content":"fresh report"}),
            ),
            (
                "exec.run".to_string(),
                json!({"program":program,"args":args}),
            ),
        ]
    })
    .await;
    assert_ne!(
        std::fs::read_to_string(workspace.join("report.txt")).unwrap(),
        "fresh report",
        "the execution must really have overwritten the file, or this test proves nothing"
    );
    let service = GoalService::new(store.clone()).with_artifact_verifier(
        pet_loop::ArtifactVerifier::with_exe(env!("CARGO_BIN_EXE_pet-harness")),
    );
    service
        .save(
            record(vec![criterion(
                "artifact",
                json!({"path":"report.txt","expect":{"exists":true,"sha256":pet_kernel::canonical::sha256_digest(b"fresh report")}}),
            )]),
            None,
            "create",
        )
        .unwrap();
    let result = service
        .evaluate_turn("goal:w35", turn("turn:w35"), &workspace, &identity)
        .await
        .unwrap();
    assert!(!result.evidence[0].passed);
    assert_ne!(result.status, GoalStatus::Completed);
    let detail: Value =
        serde_json::from_slice(&store.get_blob(&result.evidence[0].evidence_ref).unwrap()).unwrap();
    let text = String::from_utf8_lossy(&store.get_blob(&result.evidence[0].evidence_ref).unwrap())
        .to_string();
    assert!(
        text.contains("changed"),
        "the refusal must say the bytes moved after the write: {detail}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// W51: several `exec.run` summaries in one turn
// ---------------------------------------------------------------------------
//
// A turn can run more than one `exec.run`, so the record can hold more than one per-file
// summary about the same path. They are separate claims about the same bytes, and the one
// that landed last is not therefore the truer one: what a criterion stands on is the summary
// whose recorded digest is the bytes on disk now. The tests below pin the four combinations
// that follow — a later summary that never names the path, two summaries that disagree, an
// earlier summary that was cut, and a turn whose only summary was cut.

/// One execution that leaves `file` holding `content`, through the shell every host has.
fn exec_echo(content: &str, file: &str) -> (String, Value) {
    if cfg!(windows) {
        (
            "cmd".to_string(),
            json!(["/c", format!("echo {content}> {file}")]),
        )
    } else {
        (
            "sh".to_string(),
            json!(["-c", format!("echo {content} > {file}")]),
        )
    }
}

/// One execution whose before/after difference does not fit one bounded block, so the block
/// states `complete: false` and counts what it lost.
fn exec_that_overflows_the_block() -> (String, Value) {
    if cfg!(windows) {
        (
            "cmd".to_string(),
            json!(["/c", "for /L %i in (1,1,70) do @echo cut> f%i.txt"]),
        )
    } else {
        (
            "sh".to_string(),
            json!(["-c", "for i in $(seq 1 70); do echo cut > f$i.txt; done"]),
        )
    }
}

/// The `artifacts` blocks this turn's `exec.run` calls recorded, in call order.
fn exec_summaries(store: &pet_store::Store) -> Vec<Value> {
    let events = store
        .read_all_events("session:w35", "branch:w35")
        .expect("read events");
    let operations: Vec<String> = events
        .iter()
        .filter(|event| event.category == pet_kernel::Category::ToolCall)
        .filter(|event| event.payload["toolName"] == "exec.run")
        .filter_map(|event| event.payload["operationId"].as_str().map(str::to_string))
        .collect();
    operations
        .into_iter()
        .map(|operation| {
            events
                .iter()
                .find(|event| {
                    event.category == pet_kernel::Category::ToolResult
                        && event.payload["operationId"] == operation.as_str()
                })
                .map(|event| event.payload["artifacts"].clone())
                .expect("every call is closed by a result")
        })
        .collect()
}

/// The digest one summary states for `path`, searched the way the criterion searches: a file
/// that was added or modified, never one that was removed or refused.
fn summary_digest_for(summary: &Value, path: &std::path::Path) -> Option<String> {
    let shown = pet_kernel::paths::display_path(path);
    ["added", "modified"].iter().find_map(|list| {
        summary[list].as_array().and_then(|entries| {
            entries
                .iter()
                .find(|entry| entry["path"].as_str() == Some(shown.as_str()))
                .map(|entry| entry["sha256"].as_str().unwrap_or_default().to_string())
        })
    })
}

/// Saves a one-criterion goal for `expect`, evaluates it against this turn, and returns the
/// record together with the durable detail blob every reader sees.
async fn judge_artifact(
    store: &pet_store::Store,
    workspace: &std::path::Path,
    identity: &Identity,
    expect: Value,
) -> (GoalRecord, Value) {
    let service = GoalService::new(store.clone()).with_artifact_verifier(
        pet_loop::ArtifactVerifier::with_exe(env!("CARGO_BIN_EXE_pet-harness")),
    );
    service
        .save(record(vec![criterion("artifact", expect)]), None, "create")
        .unwrap();
    let result = service
        .evaluate_turn("goal:w35", turn("turn:w35"), workspace, identity)
        .await
        .unwrap();
    let detail: Value =
        serde_json::from_slice(&store.get_blob(&result.evidence[0].evidence_ref).unwrap()).unwrap();
    (result, detail)
}

/// Case 1: a later `exec.run` in the same turn whose complete summary does not mention the
/// file.
///
/// The two summaries are claims about different work: the first measured this file's bytes,
/// the second measured a different file and had nothing to say here. A summary that never
/// names the path cannot take away the fact another summary in the same turn established —
/// and the pass still stands on the independent checker re-reading the bytes, not on either
/// record.
#[tokio::test]
async fn a_later_exec_that_never_names_the_file_does_not_retract_the_attribution() {
    let (program, args) = exec_that_writes_a_file();
    let (other_program, other_args) = exec_echo("unrelated", "other.txt");
    let (root, store, identity, workspace) = run_calls("exec-second-silent", move |_workspace| {
        vec![
            (
                "exec.run".to_string(),
                json!({"program":program,"args":args}),
            ),
            (
                "exec.run".to_string(),
                json!({"program":other_program,"args":other_args}),
            ),
        ]
    })
    .await;
    let produced = workspace.join("exec-made.txt");
    let produced_digest = pet_kernel::canonical::sha256_digest(
        &std::fs::read(&produced).expect("the first execution must really have produced the file"),
    );
    let summaries = exec_summaries(&store);
    assert_eq!(
        summaries.len(),
        2,
        "the fixture must run two executions in one turn: {summaries:?}"
    );
    assert!(
        workspace.join("other.txt").exists(),
        "the second execution must really have run, or there is no later summary"
    );
    assert_eq!(summaries[0]["complete"], true, "{}", summaries[0]);
    assert_eq!(
        summary_digest_for(&summaries[0], &produced).as_deref(),
        Some(produced_digest.as_str()),
        "the first summary attributes the file with the bytes on disk: {}",
        summaries[0]
    );
    assert_eq!(
        summaries[1]["complete"], true,
        "the second execution reached the end of the tree, so its silence is a fact: {}",
        summaries[1]
    );
    assert_eq!(
        summary_digest_for(&summaries[1], &produced),
        None,
        "the second summary must not mention the file, or this test proves nothing: {}",
        summaries[1]
    );
    let (result, detail) = judge_artifact(
        &store,
        &workspace,
        &identity,
        json!({"path":"exec-made.txt","expect":{"exists":true,"sizeMin":1,"sha256":produced_digest}}),
    )
    .await;
    assert!(
        result.evidence[0].passed,
        "a later execution that never named this path cannot retract what the earlier one \
         measured: {detail}"
    );
    assert_eq!(result.status, GoalStatus::Completed, "{detail}");
    assert_eq!(
        detail["status"], "artifact_checked",
        "the pass stands on the independent checker re-reading the bytes: {detail}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// Case 1, cut direction: the later summary is not the whole difference at all.
///
/// A block that was cut by its own bounds states nothing about a path it does not name, and
/// an already established attribution is not withdrawn because a later scan ran out of room.
#[tokio::test]
async fn a_later_cut_summary_does_not_retract_the_attribution() {
    let (program, args) = exec_that_writes_a_file();
    let (overflow_program, overflow_args) = exec_that_overflows_the_block();
    let (root, store, identity, workspace) = run_calls("exec-second-cut", move |_workspace| {
        vec![
            (
                "exec.run".to_string(),
                json!({"program":program,"args":args}),
            ),
            (
                "exec.run".to_string(),
                json!({"program":overflow_program,"args":overflow_args}),
            ),
        ]
    })
    .await;
    let produced = workspace.join("exec-made.txt");
    let produced_digest = pet_kernel::canonical::sha256_digest(
        &std::fs::read(&produced).expect("the first execution must really have produced the file"),
    );
    let summaries = exec_summaries(&store);
    assert_eq!(summaries.len(), 2, "two executions: {summaries:?}");
    assert_eq!(
        summaries[1]["complete"], false,
        "the second summary must really be cut, or this is the same case as its neighbour: {}",
        summaries[1]
    );
    assert_eq!(
        summary_digest_for(&summaries[0], &produced).as_deref(),
        Some(produced_digest.as_str()),
        "{}",
        summaries[0]
    );
    assert_eq!(
        summary_digest_for(&summaries[1], &produced),
        None,
        "the cut block does not name a file it never touched: {}",
        summaries[1]
    );
    let (result, detail) = judge_artifact(
        &store,
        &workspace,
        &identity,
        json!({"path":"exec-made.txt","expect":{"exists":true,"sizeMin":1,"sha256":produced_digest}}),
    )
    .await;
    assert!(
        result.evidence[0].passed,
        "a cut later summary states nothing about this path either way: {detail}"
    );
    assert_eq!(result.status, GoalStatus::Completed, "{detail}");
    assert_eq!(detail["status"], "artifact_checked", "{detail}");
    let _ = std::fs::remove_dir_all(&root);
}

/// Case 2, accepted half: two executions both produce the file, and only the last one's
/// record is the bytes on disk now.
///
/// The two records disagree about this path, and the disagreement is not resolved by taking
/// either at face value: the criterion stands on the record whose digest the workspace still
/// holds, which the independent checker then re-reads.
#[tokio::test]
async fn of_two_summaries_the_one_matching_disk_is_the_one_accepted() {
    let (program, args) = exec_that_writes_a_file();
    let (second_program, second_args) = exec_echo("second", "exec-made.txt");
    let (root, store, identity, workspace) = run_calls("exec-two-summaries", move |_workspace| {
        vec![
            (
                "exec.run".to_string(),
                json!({"program":program,"args":args}),
            ),
            (
                "exec.run".to_string(),
                json!({"program":second_program,"args":second_args}),
            ),
        ]
    })
    .await;
    let produced = workspace.join("exec-made.txt");
    let produced_digest = pet_kernel::canonical::sha256_digest(
        &std::fs::read(&produced).expect("the file must really be on disk"),
    );
    let summaries = exec_summaries(&store);
    assert_eq!(summaries.len(), 2, "two executions: {summaries:?}");
    let first = summary_digest_for(&summaries[0], &produced)
        .expect("the first execution added this file, so its record names it");
    let second = summary_digest_for(&summaries[1], &produced)
        .expect("the second execution modified this file, so its record names it");
    assert_ne!(
        first, second,
        "the two executions must have left different bytes, or there is nothing to disagree \
         about: {summaries:?}"
    );
    assert_eq!(
        second, produced_digest,
        "only the last record is the bytes on disk now: {summaries:?}"
    );
    assert_ne!(first, produced_digest, "{summaries:?}");
    let (result, detail) = judge_artifact(
        &store,
        &workspace,
        &identity,
        json!({"path":"exec-made.txt","expect":{"exists":true,"sizeMin":1,"sha256":produced_digest}}),
    )
    .await;
    assert!(
        result.evidence[0].passed,
        "the record that agrees with the workspace is evidence about the workspace: {detail}"
    );
    assert_eq!(result.status, GoalStatus::Completed, "{detail}");
    assert_eq!(detail["status"], "artifact_checked", "{detail}");
    let _ = std::fs::remove_dir_all(&root);
}

/// Case 2, refused half: the same turn, with the criterion asking for the digest the
/// superseded summary recorded.
///
/// That digest really is in a durable record this turn wrote — and it is still not evidence
/// about this file, because the bytes on disk are not it. Two disagreeing records are not
/// averaged into a pass: neither may stand on its own, and the surviving fact is the one the
/// workspace still holds.
#[tokio::test]
async fn a_summary_the_next_execution_superseded_cannot_carry_the_verdict() {
    let (program, args) = exec_that_writes_a_file();
    let (second_program, second_args) = exec_echo("second", "exec-made.txt");
    let (root, store, identity, workspace) = run_calls("exec-superseded", move |_workspace| {
        vec![
            (
                "exec.run".to_string(),
                json!({"program":program,"args":args}),
            ),
            (
                "exec.run".to_string(),
                json!({"program":second_program,"args":second_args}),
            ),
        ]
    })
    .await;
    let produced = workspace.join("exec-made.txt");
    let on_disk = pet_kernel::canonical::sha256_digest(
        &std::fs::read(&produced).expect("the file must really be on disk"),
    );
    let summaries = exec_summaries(&store);
    assert_eq!(summaries.len(), 2, "two executions: {summaries:?}");
    let superseded = summary_digest_for(&summaries[0], &produced)
        .expect("the first execution's record names this file");
    assert_ne!(
        superseded, on_disk,
        "the digest the criterion will ask for must be the one the workspace no longer holds: \
         {summaries:?}"
    );
    assert_eq!(
        summary_digest_for(&summaries[1], &produced).as_deref(),
        Some(on_disk.as_str()),
        "the last execution's record is the bytes on disk: {summaries:?}"
    );
    let (result, detail) = judge_artifact(
        &store,
        &workspace,
        &identity,
        json!({"path":"exec-made.txt","expect":{"exists":true,"sizeMin":1,"sha256":superseded}}),
    )
    .await;
    assert!(
        !result.evidence[0].passed,
        "a digest a later execution moved away from is not evidence about the file in hand, \
         even though this turn's record states it: {detail}"
    );
    assert_ne!(result.status, GoalStatus::Completed);
    assert_eq!(detail["status"], "artifact_unproven", "{detail}");
    let reason = detail["reason"].as_str().unwrap_or_default();
    assert!(
        reason.contains("does not satisfy"),
        "the refusal is about the declared expectation the workspace cannot meet: {reason}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// Case 3: the turn's first summary was cut, the second one is the whole difference and names
/// the file.
///
/// The pass is allowed — the complete summary says what this file was left as, and the
/// independent checker re-reads the bytes — and it stands on that summary alone, not on the
/// two records agreeing.
#[tokio::test]
async fn a_complete_second_summary_carries_the_pass_the_cut_one_could_not() {
    let (overflow_program, overflow_args) = exec_that_overflows_the_block();
    let (second_program, second_args) = exec_echo("second", "exec-made.txt");
    let (root, store, identity, workspace) =
        run_calls("exec-cut-then-complete", move |_workspace| {
            vec![
                (
                    "exec.run".to_string(),
                    json!({"program":overflow_program,"args":overflow_args}),
                ),
                (
                    "exec.run".to_string(),
                    json!({"program":second_program,"args":second_args}),
                ),
            ]
        })
        .await;
    let produced = workspace.join("exec-made.txt");
    let produced_digest = pet_kernel::canonical::sha256_digest(
        &std::fs::read(&produced).expect("the second execution must really have produced the file"),
    );
    let summaries = exec_summaries(&store);
    assert_eq!(summaries.len(), 2, "two executions: {summaries:?}");
    assert_eq!(
        summaries[0]["complete"], false,
        "the first summary must really be cut, or this is the wrong case: {}",
        summaries[0]
    );
    assert_eq!(
        summaries[1]["complete"], true,
        "and the second must be the whole difference it measured: {}",
        summaries[1]
    );
    assert_eq!(
        summary_digest_for(&summaries[1], &produced).as_deref(),
        Some(produced_digest.as_str()),
        "the complete summary names the file with the bytes on disk: {}",
        summaries[1]
    );
    let (result, detail) = judge_artifact(
        &store,
        &workspace,
        &identity,
        json!({"path":"exec-made.txt","expect":{"exists":true,"sizeMin":1,"sha256":produced_digest}}),
    )
    .await;
    assert!(
        result.evidence[0].passed,
        "the complete summary establishes the file, so the criterion may stand on it: {detail}"
    );
    assert_eq!(result.status, GoalStatus::Completed, "{detail}");
    assert_eq!(detail["status"], "artifact_checked", "{detail}");
    let _ = std::fs::remove_dir_all(&root);
}

/// Case 3, the narration clause: a pass that stands on the second summary must still say the
/// first one was cut. Silence here would let a reader believe the turn's records agreed.
///
/// This clause was red when it was written: `evaluate_artifact` reported
/// `ARTIFACT_SCOPE_NOTE` on every pass and dropped `execution_gap` entirely, so an earlier cut
/// summary left no trace in the record. The pass path now appends the gap beside the scope
/// note (`goals/service.rs`, the `execution_gap` match before the `Ok(...)`), which is what
/// makes this assertion hold — it is not an `#[ignore]`d aspiration any more.
#[tokio::test]
async fn a_pass_that_stood_on_the_second_summary_says_the_first_was_cut() {
    let (overflow_program, overflow_args) = exec_that_overflows_the_block();
    let (second_program, second_args) = exec_echo("second", "exec-made.txt");
    let (root, store, identity, workspace) =
        run_calls("exec-narrates-the-cut", move |_workspace| {
            vec![
                (
                    "exec.run".to_string(),
                    json!({"program":overflow_program,"args":overflow_args}),
                ),
                (
                    "exec.run".to_string(),
                    json!({"program":second_program,"args":second_args}),
                ),
            ]
        })
        .await;
    let produced = workspace.join("exec-made.txt");
    let produced_digest = pet_kernel::canonical::sha256_digest(
        &std::fs::read(&produced).expect("the second execution must really have produced the file"),
    );
    let summaries = exec_summaries(&store);
    assert_eq!(summaries[0]["complete"], false, "{}", summaries[0]);
    let (result, detail) = judge_artifact(
        &store,
        &workspace,
        &identity,
        json!({"path":"exec-made.txt","expect":{"exists":true,"sizeMin":1,"sha256":produced_digest}}),
    )
    .await;
    assert!(result.evidence[0].passed, "{detail}");
    let reason = detail["reason"].as_str().unwrap_or_default();
    assert!(
        reason.contains("not the whole difference"),
        "the pass must say an earlier summary in this turn was cut rather than let the record \
         read as if every scan agreed: {reason}"
    );
    let _ = std::fs::remove_dir_all(&root);
}

/// Case 4: the only summary in the turn is cut, and the file is inside the part that fits.
///
/// Naming the path is not enough: the lists are a prefix cut by the record's bounds, so which
/// files appear in them follows the cut rather than the work. The refusal quotes what the
/// block dropped, so the loss is stated rather than silent.
#[tokio::test]
async fn a_cut_summary_naming_the_file_still_refuses_the_artifact() {
    let (overflow_program, overflow_args) = exec_that_overflows_the_block();
    let (root, store, identity, workspace) = run_calls("exec-only-cut", move |_workspace| {
        vec![(
            "exec.run".to_string(),
            json!({"program":overflow_program,"args":overflow_args}),
        )]
    })
    .await;
    let named = workspace.join("f1.txt");
    assert!(
        named.exists(),
        "the execution must really have produced the file"
    );
    let summaries = exec_summaries(&store);
    assert_eq!(summaries.len(), 1, "one execution: {summaries:?}");
    assert_eq!(
        summaries[0]["complete"], false,
        "the block must really be cut: {}",
        summaries[0]
    );
    let dropped = &summaries[0]["dropped"];
    assert!(
        summary_digest_for(&summaries[0], &named).is_some(),
        "the file must sit inside the part that fits, so the refusal is about the cut and not \
         about the file: {}",
        summaries[0]
    );
    let (result, detail) = judge_artifact(
        &store,
        &workspace,
        &identity,
        json!({"path":"f1.txt","expect":{"exists":true,"sizeMin":1}}),
    )
    .await;
    assert!(
        !result.evidence[0].passed,
        "a named file inside a prefix of the difference is still not the difference: {detail}"
    );
    assert_ne!(result.status, GoalStatus::Completed);
    assert_eq!(detail["status"], "artifact_unproven", "{detail}");
    let reason = detail["reason"].as_str().unwrap_or_default();
    assert!(
        reason.contains("complete:false") && reason.contains("not the whole difference"),
        "the refusal must say the block was cut rather than read like a rule about exec.run: \
         {reason}"
    );
    for list in ["added", "modified", "removed", "refused"] {
        let count = dropped[list].as_u64().expect("every list is counted");
        assert!(
            reason.contains(&format!("{list}:{count}")),
            "the refusal must quote dropped.{list} = {count}; it reads: {reason}"
        );
    }
    assert!(
        reason.contains("not artifact evidence"),
        "and it must still say the command's stdout is not the evidence: {reason}"
    );
    let _ = std::fs::remove_dir_all(&root);
}
