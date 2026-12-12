//! Goal product semantics: no implicit ceiling, autonomous open goals, the tools a goal
//! turn may use, completion claims that are not negations, and a workspace digest that a
//! real repository can afford.

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use serde_json::json;

use pet_harness::goals::{
    AcceptanceSpec, GoalBudget, GoalDecision, GoalRecord, GoalService, GoalStatus, HarnessGoalPort,
    Independence, TurnObservation,
};
use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_rpc::GoalPort;

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-goal-product-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

struct Fixture {
    root: PathBuf,
    provider: Arc<ScriptedProvider>,
    harness: Arc<Harness>,
}

impl Fixture {
    fn new(label: &str, turns: Vec<ScriptedTurn>) -> Fixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        let provider = Arc::new(ScriptedProvider::new(Script::new(turns)));
        let mut config = HarnessConfig::new(root.join("store"), &workspace);
        config.profile_id = "profile:goal-product".into();
        config.workspace_id = "workspace:goal-product".into();
        let harness = Arc::new(
            Harness::open(config)
                .expect("the harness opens")
                .with_provider(provider.clone()),
        );
        Fixture {
            root,
            provider,
            harness,
        }
    }

    fn save_goal(&self, id: &str, budget: GoalBudget) -> GoalRecord {
        let acceptance: AcceptanceSpec = serde_json::from_value(json!({
            "mode": "all",
            "criteria": [{
                "id": "manual:review",
                "statement": "The user approves the finished report",
                "required": true,
                "kind": "manual",
                "evidence": {},
                "independence": "user_attested"
            }]
        }))
        .unwrap();
        let goal = GoalRecord::create(
            id,
            "Keep improving the report until the user approves it",
            &self.harness.config().workspace_id,
            "config:goal-product",
            acceptance,
            budget,
            true,
        )
        .expect("goal");
        GoalService::new(self.harness.store().clone())
            .save(goal.clone(), None, "mutation:create")
            .expect("save");
        goal
    }

    async fn run_goal(&self, id: &str) -> GoalRecord {
        self.harness
            .run_goal(
                id,
                self.harness.instance_identity(),
                pet_kernel::CancelToken::new(),
            )
            .await
            .expect("goal run")
    }

    fn service(&self) -> GoalService {
        GoalService::new(self.harness.store().clone())
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_goal_with_no_stated_ceiling_keeps_working_until_it_proposes_completion() {
    let fixture = Fixture::new(
        "default-ceiling",
        vec![
            ScriptedTurn::text("step one: normalize the headings"),
            ScriptedTurn::text("step two: rewrite the conclusion"),
            ScriptedTurn::text("DONE"),
        ],
    );
    let goal = fixture.save_goal("goal:open", GoalBudget::default());
    let settled = fixture.run_goal(&goal.goal_id).await;

    assert_eq!(
        fixture.provider.call_count(),
        3,
        "an open goal must buy the next turn on its own; the old default stopped after 20 \
         continuations, but a manual criterion stopped it after the first turn"
    );
    assert_eq!(settled.consumed_turns.len(), 3);
    assert_eq!(
        settled.budget_spent.continuations, 3,
        "three goal work turns are three continuations; the first is not free"
    );
    assert_eq!(settled.completion_proposals, 1);
    assert_eq!(
        settled.status,
        GoalStatus::WaitingUser,
        "a manual criterion is attested by the user, and the model's DONE is the moment to ask"
    );
    assert_ne!(settled.status, GoalStatus::Completed);
    assert!(
        !settled.budget.has_explicit_limit(),
        "a model-created goal must carry no implicit ceiling: {:?}",
        settled.budget
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn an_explicit_limit_pauses_and_resume_can_raise_it_without_losing_the_goal() {
    let fixture = Fixture::new(
        "explicit-limit",
        vec![
            ScriptedTurn::text("first attempt"),
            ScriptedTurn::text("second attempt"),
            ScriptedTurn::text("DONE"),
        ],
    );
    let goal = fixture.save_goal(
        "goal:limited",
        GoalBudget {
            max_continuations: Some(1),
            ..GoalBudget::default()
        },
    );
    let paused = fixture.run_goal(&goal.goal_id).await;
    assert_eq!(paused.status, GoalStatus::Paused);
    assert_eq!(
        paused.consumed_turns.len(),
        1,
        "one continuation buys one goal work turn, the first included"
    );
    assert_eq!(paused.budget_spent.continuations, 1);
    assert_eq!(fixture.provider.call_count(), 1);
    assert!(
        paused.next_action.contains("budget"),
        "{}",
        paused.next_action
    );

    let (revision, _) = fixture.service().read(&goal.goal_id).unwrap().unwrap();
    let port = HarnessGoalPort::new(
        fixture.harness.store().clone(),
        &fixture.harness.config().workspace_id,
        "config:goal-product",
    )
    .with_harness(fixture.harness.as_ref().clone());
    let resumed = port
        .resume(&json!({
            "goalId": goal.goal_id,
            "expectedRevision": revision,
            "budgetAdd": {"addContinuations": 5},
            "mutationId": "mutation:raise-budget"
        }))
        .unwrap();
    assert_eq!(resumed["accepted"], true, "{resumed}");
    assert_eq!(resumed["status"], "active", "{resumed}");
    assert_eq!(resumed["budget"]["maxContinuations"], 6);

    let (_, after) = fixture.service().read(&goal.goal_id).unwrap().unwrap();
    assert_eq!(
        after.consumed_turns.len(),
        1,
        "resume must not forget turns"
    );
    assert_eq!(after.evidence.len(), 1, "resume must not clear evidence");
    assert_eq!(after.acceptance.criteria[0].id, "manual:review");

    let finished = fixture.run_goal(&goal.goal_id).await;
    assert_eq!(finished.status, GoalStatus::WaitingUser);
    assert_eq!(finished.consumed_turns.len(), 3);
    assert_eq!(finished.completion_proposals, 1);
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_goal_turn_offers_task_tools_but_not_more_goals() {
    let fixture = Fixture::new("goal-tools", vec![ScriptedTurn::text("DONE")]);
    let goal = fixture.save_goal("goal:tools", GoalBudget::default());
    let _ = fixture.run_goal(&goal.goal_id).await;
    let request = fixture.provider.last_request().expect("the goal turn ran");
    let names: Vec<&str> = request
        .tools
        .iter()
        .map(|tool| tool.name.as_str())
        .collect();
    for required in ["task.spawn", "task.list", "task.resume"] {
        assert!(
            names.contains(&required),
            "a goal turn must be able to fan out under the same task service: {names:?}"
        );
    }
    assert!(!names.contains(&"goal.create"), "{names:?}");
    let update = request
        .tools
        .iter()
        .find(|tool| tool.name == "goal.update")
        .expect("a continuation can submit its current goal for acceptance");
    assert_eq!(
        update.parameters["properties"]["status"]["enum"],
        json!(["submit_review"])
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_goal_continuation_over_the_ui_offers_schedule_tools() {
    use pet_kernel::event::Category;
    use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};

    let fixture = Fixture::new("goal-schedule", vec![ScriptedTurn::text("DONE")]);
    let goal = fixture.save_goal("goal:schedule", GoalBudget::default());
    let (revision, _) = fixture.service().read(&goal.goal_id).unwrap().unwrap();

    let server = fixture.harness.clone().server();
    let (client, peer) = tokio::io::duplex(65_536);
    let served = tokio::spawn(pet_rpc::server::serve_stream(server, peer));
    let (reader, mut writer) = tokio::io::split(client);
    let mut lines = BufReader::new(reader).lines();

    let hello = json!({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "hello",
        "params": {
            "protocolVersion": "ipc/1",
            "minProtocolVersion": "ipc/1",
            "clientKind": "test",
            "clientVersion": "1",
            "transport": "windows-named-pipe",
            "features": [{"name": "scheduleHost.v1", "required": true}]
        }
    });
    writer
        .write_all(format!("{hello}\n").as_bytes())
        .await
        .unwrap();
    let hello_saw_schedule = loop {
        let line = tokio::time::timeout(Duration::from_secs(10), lines.next_line())
            .await
            .unwrap()
            .unwrap()
            .unwrap();
        let reply: serde_json::Value = serde_json::from_str(&line).unwrap();
        if reply["id"] != 1 {
            continue;
        }
        break reply["result"]["featuresAccepted"]
            .as_array()
            .is_some_and(|features| features.iter().any(|feature| feature == "scheduleHost.v1"));
    };
    assert!(
        hello_saw_schedule,
        "the connection has to accept scheduleHost.v1 for this test to mean anything"
    );

    let identity = fixture.harness.instance_identity();
    let submit = json!({
        "jsonrpc": "2.0",
        "id": 2,
        "method": "session.submit",
        "params": {
            "identity": identity.to_value(),
            "submission": {
                "submissionId": "submission:goal-schedule",
                "payload": {
                    "text": "continue the goal",
                    "sourceKind": "ui",
                    "goalContinuation": {
                        "goalId": goal.goal_id,
                        "expectedRevision": revision
                    }
                }
            }
        }
    });
    writer
        .write_all(format!("{submit}\n").as_bytes())
        .await
        .unwrap();
    let submit_reply = loop {
        let line = tokio::time::timeout(Duration::from_secs(10), lines.next_line())
            .await
            .unwrap()
            .unwrap()
            .unwrap();
        let reply: serde_json::Value = serde_json::from_str(&line).unwrap();
        if reply["id"] != 2 {
            continue;
        }
        assert!(reply.get("error").is_none(), "{reply}");
        break reply;
    };

    // "The submission was accepted" is not "the model was asked": the turn runs on the
    // harness's own task. Wait for the request itself — the one fact this assertion needs —
    // and if it never arrives say what the goal and the turn actually did, instead of only
    // "the turn ran".
    let mut waited_ms = 0;
    let request = loop {
        if let Some(request) = fixture.provider.last_request() {
            break request;
        }
        if waited_ms >= 10_000 {
            let (_, goal_now) = fixture
                .service()
                .read(&goal.goal_id)
                .unwrap()
                .expect("the goal exists");
            let events: Vec<String> = fixture
                .harness
                .store()
                .read_all_events(&identity.session_id, &identity.branch_id)
                .unwrap_or_default()
                .iter()
                .rev()
                .take(12)
                .map(|event| {
                    let mark = event.payload["outcome"]
                        .as_str()
                        .or(event.payload["terminalState"].as_str())
                        .or(event.payload["reason"].as_str())
                        .unwrap_or("-");
                    format!(
                        "{:?}/{}@{}",
                        event.category,
                        mark,
                        event.identity.turn_id.as_deref().unwrap_or("-")
                    )
                })
                .collect();
            panic!(
                "the goal continuation never reached the model: calls={} requests={} \
                 goal={:?} lastTurn={:?} turns={} spent={:?} reply={} events={:?}",
                fixture.provider.call_count(),
                fixture.provider.requests().len(),
                (goal_now.status, goal_now.next_action.clone()),
                goal_now.last_turn_id,
                goal_now.consumed_turns.len(),
                goal_now.budget_spent,
                submit_reply,
                events,
            );
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
        waited_ms += 20;
    };
    let names: Vec<&str> = request
        .tools
        .iter()
        .map(|tool| tool.name.as_str())
        .collect();
    for required in ["schedule.create", "schedule.list", "schedule.cancel"] {
        assert!(
            names.contains(&required),
            "a UI goal continuation must be able to schedule: {names:?}"
        );
    }

    for _ in 0..500 {
        let events = fixture
            .harness
            .store()
            .read_all_events(&identity.session_id, &identity.branch_id)
            .unwrap_or_default();
        if events
            .iter()
            .any(|event| event.category == Category::TurnTerminal)
        {
            break;
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    drop(writer);
    drop(lines);
    let _ = served.await;
    fixture.cleanup();
}

fn link_dir(target: &Path, link: &Path) -> bool {
    #[cfg(unix)]
    {
        std::os::unix::fs::symlink(target, link).is_ok()
    }
    #[cfg(windows)]
    {
        if std::os::windows::fs::symlink_dir(target, link).is_ok() {
            return true;
        }
        std::process::Command::new("cmd")
            .args(["/C", "mklink", "/J"])
            .arg(link)
            .arg(target)
            .status()
            .map(|status| status.success())
            .unwrap_or(false)
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = (target, link);
        false
    }
}

#[test]
fn workspace_digest_skips_links_ignores_build_trees_and_bounds_content_reads() {
    let root = temp_root_digest("digest");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(workspace.join("target")).unwrap();
    std::fs::create_dir_all(workspace.join(".git")).unwrap();
    std::fs::write(workspace.join("a.txt"), b"hello").unwrap();
    std::fs::write(
        workspace.join("target/huge.bin"),
        vec![7u8; 2 * 1024 * 1024],
    )
    .unwrap();
    std::fs::write(
        workspace.join(".git/config"),
        b"[core]\n\trepositoryformatversion = 0\n",
    )
    .unwrap();

    let first = pet_tools::workspace_identity::digest(&workspace).unwrap();
    assert!(!first.truncated);

    // A change inside an ignored build or VCS tree is not a source change.
    std::fs::write(
        workspace.join("target/huge.bin"),
        vec![8u8; 2 * 1024 * 1024],
    )
    .unwrap();
    std::fs::write(workspace.join(".git/config"), b"changed metadata").unwrap();
    let ignored = pet_tools::workspace_identity::digest(&workspace).unwrap();
    assert_eq!(first.digest, ignored.digest);

    // A same-size rewrite with the timestamp restored is exactly what metadata alone would
    // miss; the bounded content hash has to notice it.
    let path = workspace.join("a.txt");
    let original = std::fs::metadata(&path).unwrap().modified().unwrap();
    std::fs::write(&path, b"world").unwrap();
    std::fs::OpenOptions::new()
        .write(true)
        .open(&path)
        .unwrap()
        .set_modified(original)
        .unwrap();
    let rewritten = pet_tools::workspace_identity::digest(&workspace).unwrap();
    assert_ne!(
        ignored.digest, rewritten.digest,
        "a same-size, same-mtime rewrite must still change the digest"
    );

    // Content reads stay bounded even when the tree is not.
    let bulk = root.join("workspace-bulk");
    std::fs::create_dir_all(&bulk).unwrap();
    for index in 0..40 {
        std::fs::write(
            bulk.join(format!("part-{index}.bin")),
            vec![index as u8; 256 * 1024],
        )
        .unwrap();
    }
    let bounded = pet_tools::workspace_identity::digest(&bulk).unwrap();
    assert!(
        bounded.content_bytes <= pet_tools::workspace_identity::CONTENT_HASH_BUDGET_BYTES,
        "the digest read {} content bytes, over its stated bound",
        bounded.content_bytes
    );

    // A link is never followed: a change behind it cannot alter the workspace digest.
    let outside = root.join("outside");
    std::fs::create_dir_all(&outside).unwrap();
    std::fs::write(outside.join("moved.txt"), b"one").unwrap();
    let link = workspace.join("linked");
    if link_dir(&outside, &link) {
        let with_link = pet_tools::workspace_identity::digest(&workspace).unwrap();
        std::fs::write(outside.join("moved.txt"), b"two").unwrap();
        let after_target_change = pet_tools::workspace_identity::digest(&workspace).unwrap();
        assert_eq!(
            with_link.digest, after_target_change.digest,
            "a digest that follows the link is reading outside the workspace"
        );
        assert!(
            with_link.symlinks >= 1,
            "a link nobody followed is still part of the tree and has to be reported"
        );
    } else {
        eprintln!("symlink creation is unavailable on this host; skipping the link assertions");
    }

    let _ = std::fs::remove_dir_all(&root);
}

fn temp_root_digest(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-goal-digest-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

// ---------------------------------------------------------------------------
// Goal autonomy, second pass: the states a goal must not sit in.
//
// Each test below states one thing a person can observe: an open goal must stop when no
// turn can change its verdict, a person's "I checked" must not close unfinished machine
// work and must not be erased by the next turn, a budget the user did not state must stay
// unstated, and a link the walker refused to follow must still be part of the tree.
// ---------------------------------------------------------------------------

fn exit_command(code: i32) -> serde_json::Value {
    if cfg!(windows) {
        json!([
            "C:/Windows/System32/cmd.exe",
            "/D",
            "/C",
            format!("exit {code}")
        ])
    } else {
        json!(["/bin/sh", "-c", format!("exit {code}")])
    }
}

fn machine_check(id: &str, required: bool, exit: i32) -> serde_json::Value {
    json!({
        "id": id,
        "statement": format!("{id} runs"),
        "required": required,
        "kind": "check",
        "evidence": {
            "command": exit_command(exit),
            "cwd": ".",
            "timeoutMs": 5_000,
            "maxOutputBytes": 4_096,
            "expectedExit": 0
        },
        "independence": "machine"
    })
}

fn manual_criterion(id: &str) -> serde_json::Value {
    json!({
        "id": id,
        "statement": "a person checked the result",
        "required": true,
        "kind": "manual",
        "evidence": {},
        "independence": "user_attested"
    })
}

fn observation(turn_id: &str, model_done: bool) -> TurnObservation {
    TurnObservation {
        turn_id: turn_id.into(),
        attempt: 1,
        workspace_digest: String::new(),
        action_digest: format!("action:{turn_id}"),
        artifact_digest: format!("artifact:{turn_id}"),
        new_facts_digest: format!("facts:{turn_id}"),
        work_requests: 0,
        active_ms: 10,
        waiting_user: false,
        blocked: false,
        model_done,
        evidence: vec![],
    }
}

impl Fixture {
    fn save_acceptance(
        &self,
        id: &str,
        criteria: serde_json::Value,
        budget: GoalBudget,
    ) -> GoalRecord {
        let acceptance: AcceptanceSpec =
            serde_json::from_value(json!({"mode": "all", "criteria": criteria})).unwrap();
        let goal = GoalRecord::create(
            id,
            "keep the workspace honest",
            &self.harness.config().workspace_id,
            "config:goal-product",
            acceptance,
            budget,
            true,
        )
        .expect("goal");
        self.service()
            .save(goal.clone(), None, &format!("mutation:create-{id}"))
            .expect("save");
        goal
    }

    fn port(&self) -> HarnessGoalPort {
        HarnessGoalPort::new(
            self.harness.store().clone(),
            &self.harness.config().workspace_id,
            "config:goal-product",
        )
    }

    /// One judged turn against this fixture's workspace, the way the runner judges one.
    async fn judge(&self, id: &str, turn_id: &str, model_done: bool) -> GoalRecord {
        let identity = self.harness.instance_identity().with_turn(turn_id);
        self.service()
            .evaluate_turn(
                id,
                observation(turn_id, model_done),
                &self.harness.config().workspace,
                &identity,
            )
            .await
            .expect("judged turn")
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn workspace_goals_are_not_hidden_by_a_global_page_of_other_workspaces() {
    let fixture = Fixture::new("list-workspace", vec![]);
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
    let service = fixture.service();
    for index in 0..200 {
        let other = GoalRecord::create(
            &format!("goal:a-{index:03}"),
            "another workspace's goal",
            "workspace:other",
            "config:other",
            acceptance.clone(),
            GoalBudget::default(),
            true,
        )
        .unwrap();
        service
            .save(other, None, &format!("mutation:other-{index}"))
            .unwrap();
    }
    let visible = fixture.save_goal("goal:zzz-visible", GoalBudget::default());
    let listed = fixture.port().list(&json!({})).unwrap();
    let goals = listed["goals"].as_array().expect("a goal list");
    assert!(
        goals.iter().any(|goal| goal["goalId"] == visible.goal_id),
        "a global page of other workspaces' goals hid this workspace's goal: {listed}"
    );
    assert_eq!(
        goals.len(),
        1,
        "the page must only contain this workspace's goals: {listed}"
    );
    assert_eq!(goals[0]["goalId"], visible.goal_id);
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn an_optional_red_finding_pauses_instead_of_buying_more_turns() {
    let fixture = Fixture::new(
        "optional-red",
        vec![
            ScriptedTurn::text("working on it"),
            ScriptedTurn::text("still working"),
        ],
    );
    let goal = fixture.save_acceptance(
        "goal:optional-red",
        json!([
            machine_check("check:pass", true, 0),
            machine_check("check:red", false, 7),
        ]),
        GoalBudget::default(),
    );
    let settled = tokio::time::timeout(Duration::from_secs(20), fixture.run_goal(&goal.goal_id))
        .await
        .expect("an open goal must stop when no turn can change its verdict");
    assert_eq!(
        settled.status,
        GoalStatus::Paused,
        "{}",
        settled.next_action
    );
    assert_eq!(settled.last_decision, GoalDecision::Pause);
    assert!(
        settled.next_action.contains("check:red"),
        "the stop sentence has to name the finding that blocks completion: {}",
        settled.next_action
    );
    assert!(
        !settled.uncovered.iter().any(|id| id == "check:red"),
        "an optional criterion is not an uncovered required one: {:?}",
        settled.uncovered
    );
    assert_eq!(
        fixture.provider.call_count(),
        1,
        "a verdict no turn can change must not buy a second turn"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_goal_with_no_required_criterion_pauses_before_any_turn() {
    let fixture = Fixture::new("all-optional", vec![ScriptedTurn::text("working")]);
    let mut goal = fixture.save_acceptance(
        "goal:all-optional",
        json!([machine_check("check:any", true, 0)]),
        GoalBudget::default(),
    );
    // A record written before the create guard existed: no criterion is required.
    goal.acceptance.criteria[0].required = false;
    let (revision, _) = fixture.service().read(&goal.goal_id).unwrap().unwrap();
    let goal_id = goal.goal_id.clone();
    fixture
        .service()
        .save(goal, Some(revision), "mutation:legacy-optional")
        .unwrap();

    let settled = tokio::time::timeout(Duration::from_secs(20), fixture.run_goal(&goal_id))
        .await
        .expect("a goal with no required criterion must not spin");
    assert_eq!(
        settled.status,
        GoalStatus::Paused,
        "{}",
        settled.next_action
    );
    assert!(
        settled.next_action.contains("no required criterion"),
        "{}",
        settled.next_action
    );
    assert_eq!(
        fixture.provider.call_count(),
        0,
        "there is nothing for a turn to prove"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_goal_with_only_optional_criteria_is_refused_at_the_write_surface() {
    use pet_rpc::GoalPort;
    let fixture = Fixture::new("optional-create", vec![]);
    let refused = fixture
        .port()
        .create(&json!({
            "objective": "improve the report",
            "acceptance": {"mode": "all", "criteria": [
                {"id": "review", "statement": "s", "required": false, "kind": "manual",
                 "evidence": {}, "independence": "user_attested"}
            ]},
            "confirmedBy": "user_clicked_continue_until_done",
            "mutationId": "mutation:create-all-optional"
        }))
        .unwrap();
    assert_eq!(refused["accepted"], json!(false), "{refused}");
    assert_eq!(
        refused["reason"],
        json!("acceptance_has_no_required_criterion"),
        "{refused}"
    );
    assert_eq!(fixture.harness.store().goal_list(10).unwrap().len(), 0);
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn acceptance_mode_any_is_refused_instead_of_silently_read_as_all() {
    use pet_rpc::GoalPort;
    let fixture = Fixture::new("mode-any", vec![]);
    let refused = fixture.port().create(&json!({
        "objective": "improve the report",
        "acceptance": {"mode": "any", "criteria": [manual_criterion("review")]},
        "confirmedBy": "user_clicked_continue_until_done",
        "mutationId": "mutation:create-any"
    }));
    let fault = refused.expect_err("a mode the engine cannot honour is not a choice");
    assert!(
        fault.message.contains("any"),
        "the refusal has to name the mode: {}",
        fault.message
    );
    assert_eq!(fixture.harness.store().goal_list(10).unwrap().len(), 0);
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_manual_attestation_cannot_close_a_goal_with_a_red_machine_criterion() {
    let fixture = Fixture::new("attest-red", vec![]);
    let goal = fixture.save_acceptance(
        "goal:attest-red",
        json!([
            machine_check("check:red", true, 7),
            manual_criterion("review")
        ]),
        GoalBudget::default(),
    );
    let judged = fixture.judge(&goal.goal_id, "turn:one", false).await;
    assert!(
        judged.uncovered.contains(&"check:red".to_string()),
        "{:?}",
        judged.uncovered
    );
    let (revision, _) = fixture.service().read(&goal.goal_id).unwrap().unwrap();
    let digest = judged
        .evidence
        .iter()
        .find(|item| item.criterion_id == "check:red")
        .unwrap()
        .workspace_digest
        .clone();
    let error = fixture
        .service()
        .attest_manual(
            &goal.goal_id,
            revision,
            "review",
            &digest,
            1,
            "mutation:attest",
        )
        .unwrap_err();
    assert!(
        error.contains("check:red"),
        "the refusal has to name the machine criterion that is still red: {error}"
    );
    let (_, after) = fixture.service().read(&goal.goal_id).unwrap().unwrap();
    assert_eq!(
        after.status, judged.status,
        "a refused attestation must not move the goal"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_manual_attestation_waits_for_a_completion_proposal() {
    let fixture = Fixture::new("attest-proposal", vec![]);
    let goal = fixture.save_acceptance(
        "goal:attest-proposal",
        json!([
            machine_check("check:pass", true, 0),
            manual_criterion("review")
        ]),
        GoalBudget::default(),
    );
    let working = fixture.judge(&goal.goal_id, "turn:one", false).await;
    assert_eq!(working.status, GoalStatus::Active);
    assert_eq!(working.completion_proposals, 0);
    let (revision, _) = fixture.service().read(&goal.goal_id).unwrap().unwrap();
    let digest = working
        .evidence
        .iter()
        .find(|item| item.criterion_id == "review")
        .unwrap()
        .workspace_digest
        .clone();
    let error = fixture
        .service()
        .attest_manual(
            &goal.goal_id,
            revision,
            "review",
            &digest,
            1,
            "mutation:attest-early",
        )
        .unwrap_err();
    assert!(
        error.contains("proposed completion"),
        "an attestation must wait for the model to propose completion: {error}"
    );

    let proposed = fixture.judge(&goal.goal_id, "turn:two", true).await;
    assert_eq!(proposed.status, GoalStatus::WaitingUser);
    assert_eq!(proposed.completion_proposals, 1);
    let (revision, _) = fixture.service().read(&goal.goal_id).unwrap().unwrap();
    fixture
        .service()
        .attest_manual(
            &goal.goal_id,
            revision,
            "review",
            &digest,
            1,
            "mutation:attest",
        )
        .expect("the proposal and the machine work are both in");
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_required_manual_criterion_completes_once_a_person_attests() {
    let fixture = Fixture::new("attest-completes", vec![]);
    let goal = fixture.save_acceptance(
        "goal:attest-completes",
        json!([manual_criterion("review")]),
        GoalBudget::default(),
    );
    let proposed = fixture.judge(&goal.goal_id, "turn:one", true).await;
    assert_eq!(proposed.status, GoalStatus::WaitingUser);
    let (revision, _) = fixture.service().read(&goal.goal_id).unwrap().unwrap();
    let digest = proposed.evidence[0].workspace_digest.clone();
    assert!(
        fixture
            .service()
            .attest_manual(
                &goal.goal_id,
                revision,
                "review",
                &digest,
                9,
                "mutation:attest-wrong-attempt"
            )
            .is_err(),
        "an attempt nobody judged cannot carry a person's word"
    );
    let attested = fixture
        .service()
        .attest_manual(
            &goal.goal_id,
            revision,
            "review",
            &digest,
            1,
            "mutation:attest",
        )
        .unwrap();
    assert_eq!(
        attested.status,
        GoalStatus::Completed,
        "a person's attestation is evidence of its own kind: {}",
        attested.next_action
    );
    assert_eq!(attested.last_decision, GoalDecision::Complete);
    assert!(attested.uncovered.is_empty(), "{:?}", attested.uncovered);
    assert!(
        attested.next_action.contains("user_attested")
            && attested.next_action.contains("not machine-verified"),
        "the completion sentence has to name the source of the proof: {}",
        attested.next_action
    );
    let review = attested
        .evidence
        .iter()
        .find(|item| item.criterion_id == "review")
        .unwrap();
    assert!(review.passed);
    assert_eq!(
        review.independence,
        Independence::UserAttested,
        "completion must not relabel a person's word as machine verification"
    );

    // The goal is terminal now: nobody is asked again and no further turn is bought.
    let calls = fixture.provider.call_count();
    let again = fixture.run_goal(&goal.goal_id).await;
    assert_eq!(again.status, GoalStatus::Completed);
    assert_eq!(
        fixture.provider.call_count(),
        calls,
        "a completed goal must not buy a turn to ask again"
    );
    assert!(
        fixture
            .service()
            .attest_manual(
                &goal.goal_id,
                revision + 1,
                "review",
                &digest,
                1,
                "mutation:attest-again"
            )
            .is_err(),
        "a second attestation on a completed goal is refused"
    );
    fixture.cleanup();
}

#[test]
fn completion_never_counts_a_machine_record_as_a_persons_attestation() {
    use pet_harness::goals::{Criterion, CriterionKind, Evidence};

    let acceptance: AcceptanceSpec = serde_json::from_value(json!({
        "mode": "all",
        "criteria": [{
            "id": "review",
            "statement": "a person checked the result",
            "required": true,
            "kind": "manual",
            "evidence": {},
            "independence": "user_attested"
        }]
    }))
    .unwrap();
    let [Criterion { id, .. }] = acceptance.criteria.as_slice() else {
        panic!("one criterion");
    };
    assert_eq!(acceptance.criteria[0].kind, CriterionKind::Manual);
    let digest = pet_kernel::canonical::sha256_digest(b"workspace");
    let machine = Evidence {
        criterion_id: id.clone(),
        goal_revision: 1,
        workspace_digest: digest.clone(),
        attempt: 1,
        evidence_ref: pet_kernel::canonical::sha256_digest(b"machine result"),
        independence: Independence::Machine,
        passed: true,
    };
    assert!(
        !acceptance.covered_on_resume(std::slice::from_ref(&machine), 1, &digest),
        "a machine-independence record cannot cover a manual criterion"
    );
    let mut attested = machine.clone();
    attested.independence = Independence::UserAttested;
    assert!(
        acceptance.covered_on_resume(std::slice::from_ref(&attested), 1, &digest),
        "the person's own attestation is what covers it"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn an_attestation_survives_a_turn_between_two_manual_criteria() {
    let fixture = Fixture::new("attest-durable", vec![]);
    let goal = fixture.save_acceptance(
        "goal:attest-durable",
        json!([manual_criterion("review:a"), manual_criterion("review:b")]),
        GoalBudget::default(),
    );
    let proposed = fixture.judge(&goal.goal_id, "turn:one", true).await;
    assert_eq!(proposed.status, GoalStatus::WaitingUser);
    let (revision, _) = fixture.service().read(&goal.goal_id).unwrap().unwrap();
    let digest = proposed.evidence[0].workspace_digest.clone();
    let partial = fixture
        .service()
        .attest_manual(
            &goal.goal_id,
            revision,
            "review:a",
            &digest,
            1,
            "mutation:attest-a",
        )
        .unwrap();
    assert_eq!(
        partial.status,
        GoalStatus::WaitingUser,
        "one manual criterion is still missing"
    );
    assert!(
        partial.next_action.contains("review:b"),
        "the remaining criterion is named: {}",
        partial.next_action
    );

    // The page's "continue": the goal resumes and one more turn is judged.
    let (revision, mut resumed) = fixture.service().read(&goal.goal_id).unwrap().unwrap();
    resumed.resume().unwrap();
    fixture
        .service()
        .save(resumed, Some(revision), "mutation:resume")
        .unwrap();
    let identity = fixture.harness.instance_identity().with_turn("turn:two");
    let after = fixture
        .service()
        .evaluate_turn(
            &goal.goal_id,
            observation("turn:two", true),
            &fixture.harness.config().workspace,
            &identity,
        )
        .await
        .unwrap();
    let review = after
        .evidence
        .iter()
        .find(|item| item.criterion_id == "review:a")
        .unwrap();
    assert!(
        review.passed && review.independence == Independence::UserAttested,
        "the next turn must not erase what the person confirmed: {review:?}"
    );
    let (revision, _) = fixture.service().read(&goal.goal_id).unwrap().unwrap();
    let completed = fixture
        .service()
        .attest_manual(
            &goal.goal_id,
            revision,
            "review:b",
            &digest,
            1,
            "mutation:attest-b",
        )
        .unwrap();
    assert_eq!(completed.status, GoalStatus::Completed);
    assert!(completed.next_action.contains("review:a"));
    assert!(completed.next_action.contains("review:b"));
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn raising_a_budget_leaves_an_unbounded_goal_unbounded() {
    use pet_rpc::GoalPort;
    let fixture = Fixture::new("unbounded-add", vec![]);
    let goal = fixture.save_goal("goal:unbounded-add", GoalBudget::default());
    let port = fixture.port();
    let (revision, _) = fixture.service().read(&goal.goal_id).unwrap().unwrap();
    let raised = port
        .resume(&json!({
            "goalId": goal.goal_id,
            "expectedRevision": revision,
            "budgetAdd": {"addContinuations": 5},
            "mutationId": "mutation:raise-unbounded"
        }))
        .unwrap();
    assert_eq!(raised["accepted"], json!(true), "{raised}");
    assert_eq!(
        raised["budget"]["maxContinuations"],
        json!(u64::MAX),
        "adding to an unbounded budget must not invent a ceiling: {raised}"
    );
    let (_, after) = fixture.service().read(&goal.goal_id).unwrap().unwrap();
    assert!(!after.budget.has_explicit_limit(), "{:?}", after.budget);

    let (revision, _) = fixture.service().read(&goal.goal_id).unwrap().unwrap();
    let echoed = port
        .resume(&json!({
            "goalId": goal.goal_id,
            "expectedRevision": revision,
            "budget": {"maxContinuations": u64::MAX},
            "mutationId": "mutation:echo-sentinel"
        }))
        .unwrap();
    assert_eq!(echoed["budget"]["maxContinuations"], json!(u64::MAX));
    let (_, after) = fixture.service().read(&goal.goal_id).unwrap().unwrap();
    assert!(
        !after.budget.has_explicit_limit(),
        "the card's sentinel is the same fact as no ceiling: {:?}",
        after.budget
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_stopped_goal_states_a_decision_that_matches_its_status() {
    let fixture = Fixture::new("decision", vec![ScriptedTurn::text("still working")]);
    let goal = fixture.save_acceptance(
        "goal:decision",
        json!([manual_criterion("review")]),
        GoalBudget {
            max_continuations: Some(0),
            ..GoalBudget::default()
        },
    );
    let paused = fixture.run_goal(&goal.goal_id).await;
    assert_eq!(paused.status, GoalStatus::Paused);
    assert_eq!(
        paused.last_decision,
        GoalDecision::Pause,
        "a paused goal must not still say 'continue': {}",
        paused.next_action
    );
    assert!(
        paused.consumed_turns.is_empty(),
        "a zero continuation budget buys no goal work turn"
    );
    assert_eq!(paused.budget_spent.continuations, 0);
    assert_eq!(fixture.provider.call_count(), 0);

    let cancelled = fixture.save_acceptance(
        "goal:cancel",
        json!([manual_criterion("review")]),
        GoalBudget::default(),
    );
    let cancel = pet_kernel::CancelToken::new();
    assert!(cancel.cancel("test", "2026-12-08T00:00:00Z"));
    let stopped = fixture
        .harness
        .run_goal(
            &cancelled.goal_id,
            fixture.harness.instance_identity(),
            cancel,
        )
        .await
        .unwrap();
    assert_eq!(stopped.status, GoalStatus::Cancelled);
    assert_eq!(stopped.last_decision, GoalDecision::Cancelled);
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_truncated_workspace_digest_is_named_on_the_goal() {
    let fixture = Fixture::new("truncated", vec![]);
    for index in 0..3 {
        std::fs::write(
            fixture
                .harness
                .config()
                .workspace
                .join(format!("f{index}.txt")),
            b"x",
        )
        .unwrap();
    }
    let goal = fixture.save_goal("goal:truncated", GoalBudget::default());
    let identity = fixture.harness.instance_identity().with_turn("turn:one");
    let service = fixture.service().with_workspace_file_limit(1);
    let judged = service
        .evaluate_turn(
            &goal.goal_id,
            observation("turn:one", false),
            &fixture.harness.config().workspace,
            &identity,
        )
        .await
        .unwrap();
    assert!(
        judged.next_action.contains("truncated"),
        "a digest over a prefix of the tree has to say so: {}",
        judged.next_action
    );
    fixture.cleanup();
}

/// Removing the link itself, never what it points at: a junction on Windows is removed with
/// `remove_dir`, a symlink on unix with `remove_file`.
fn remove_link(link: &Path) -> bool {
    #[cfg(unix)]
    {
        std::fs::remove_file(link).is_ok()
    }
    #[cfg(windows)]
    {
        std::fs::remove_dir(link).is_ok()
    }
    #[cfg(not(any(unix, windows)))]
    {
        let _ = link;
        false
    }
}

#[test]
fn a_link_inside_the_workspace_is_part_of_its_digest_even_though_it_is_never_followed() {
    let root = temp_root_digest("junction");
    let workspace = root.join("workspace");
    let target = root.join("outside");
    std::fs::create_dir_all(&target).unwrap();
    std::fs::write(target.join("moved.txt"), b"one").unwrap();
    let plain = pet_tools::workspace_identity::digest(&workspace).unwrap();

    let link = workspace.join("linked");
    if !link_dir(&target, &link) {
        eprintln!("link creation is unavailable on this host; skipping the link assertions");
        let _ = std::fs::remove_dir_all(&root);
        return;
    }
    let linked = pet_tools::workspace_identity::digest(&workspace).unwrap();
    assert_ne!(
        linked.digest, plain.digest,
        "a link nobody followed is still inside the tree"
    );
    assert!(
        linked.symlinks >= 1,
        "the link has to be reported, not silently pruned"
    );
    assert!(
        !linked.truncated,
        "the link is one entry; nothing was truncated"
    );

    assert!(remove_link(&link), "the link itself can be removed");
    let other = root.join("elsewhere");
    std::fs::create_dir_all(&other).unwrap();
    assert!(link_dir(&other, &link), "the link can be recreated");
    let retargeted = pet_tools::workspace_identity::digest(&workspace).unwrap();
    assert_ne!(
        retargeted.digest, linked.digest,
        "retargeting a link is a change to the workspace"
    );

    assert!(remove_link(&link));
    let removed = pet_tools::workspace_identity::digest(&workspace).unwrap();
    assert_eq!(
        removed.digest, plain.digest,
        "removing the link returns the workspace's original identity"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[test]
fn a_truncated_walk_says_so_instead_of_answering_as_if_it_saw_the_whole_tree() {
    let root = temp_root_digest("walk-limit");
    let workspace = root.join("workspace");
    for index in 0..3 {
        std::fs::write(workspace.join(format!("f{index}.txt")), b"x").unwrap();
    }
    let bounded = pet_tools::workspace_identity::digest_with_limit(&workspace, 1).unwrap();
    assert!(bounded.truncated, "one file of three is a prefix");
    assert_eq!(bounded.files, 1);
    let whole = pet_tools::workspace_identity::digest(&workspace).unwrap();
    assert!(!whole.truncated);
    assert_eq!(whole.files, 3);
    assert_ne!(
        bounded.digest, whole.digest,
        "a prefix and the whole tree are different facts"
    );
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// Stagnation: an unbounded budget is not a licence to spend turns on nothing.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn alternating_answers_pause_the_goal_and_the_user_can_resume_it() {
    use pet_harness::goals::fold::STAGNATION_TURNS;

    // Two different answers, turn after turn, with nothing else changing. The consecutive
    // repeat rule never fires (every answer differs from the one before it); the state does
    // not, and that is what has to stop the goal.
    let turns: Vec<ScriptedTurn> = (0..14)
        .map(|index| {
            if index % 2 == 0 {
                ScriptedTurn::text("attempt A: still working")
            } else {
                ScriptedTurn::text("attempt B: still working")
            }
        })
        .collect();
    let fixture = Fixture::new("stagnant-ab", turns);
    let goal = fixture.save_acceptance(
        "goal:stagnant-ab",
        json!([machine_check("check:red", true, 7)]),
        GoalBudget::default(),
    );
    let settled = tokio::time::timeout(Duration::from_secs(90), fixture.run_goal(&goal.goal_id))
        .await
        .expect("a goal that changes nothing has to stop");
    assert_eq!(
        settled.status,
        GoalStatus::Paused,
        "{}",
        settled.next_action
    );
    assert_eq!(settled.last_decision, GoalDecision::Pause);
    assert!(
        settled.next_action.contains("no progress"),
        "the stall has to be visible on the record: {}",
        settled.next_action
    );
    assert_eq!(settled.idle_turns, STAGNATION_TURNS);
    assert_eq!(
        settled.consumed_turns.len() as u64,
        STAGNATION_TURNS + 1,
        "one turn discovers the state, the next {} repeat it",
        STAGNATION_TURNS
    );

    // The continuation entry: the page's resume clears the window and the goal is active again.
    let (revision, _) = fixture.service().read(&goal.goal_id).unwrap().unwrap();
    let resumed = fixture
        .port()
        .resume(&json!({
            "goalId": goal.goal_id,
            "expectedRevision": revision,
            "mutationId": "mutation:resume-stalled"
        }))
        .unwrap();
    assert_eq!(resumed["accepted"], json!(true), "{resumed}");
    assert_eq!(resumed["status"], json!("active"), "{resumed}");
    let (_, after) = fixture.service().read(&goal.goal_id).unwrap().unwrap();
    assert_eq!(after.idle_turns, 0, "a person's resume is not a repeat");
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn ten_turns_of_real_writes_keep_the_goal_running_until_the_check_passes() {
    let root = temp_root("ten-progress");
    let workspace = root.join("workspace");
    let marker = workspace.join("done.txt");
    let mut turns = Vec::new();
    for index in 0..9 {
        turns.push(ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".into(),
            arguments: json!({
                "path": pet_kernel::paths::display_path(
                    &workspace.join(format!("notes-{index}.txt"))
                ),
                "content": format!("step {index}")
            }),
            delay_ms: None,
        }]));
        turns.push(ScriptedTurn::text("step recorded"));
    }
    turns.push(ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: "fs.write".into(),
        arguments: json!({
            "path": pet_kernel::paths::display_path(&marker),
            "content": "done"
        }),
        delay_ms: None,
    }]));
    turns.push(ScriptedTurn::text("all steps are in"));
    let provider = Arc::new(ScriptedProvider::new(Script::new(turns)));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.profile_id = "profile:goal-product".into();
    config.workspace_id = "workspace:goal-product".into();
    let harness = Arc::new(
        Harness::open(config)
            .expect("the harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(provider.clone()),
    );
    let acceptance: AcceptanceSpec = serde_json::from_value(json!({
        "mode": "all",
        "criteria": [{
            "id": "check:done",
            "statement": "the marker the run writes last exists",
            "required": true,
            "kind": "check",
            "evidence": {
                "command": if cfg!(windows) {
                    json!(["C:/Windows/System32/cmd.exe", "/D", "/C", "type done.txt"])
                } else {
                    json!(["/bin/sh", "-c", "test -f done.txt"])
                },
                "cwd": ".",
                "timeoutMs": 5_000,
                "maxOutputBytes": 4_096,
                "expectedExit": 0
            },
            "independence": "machine"
        }]
    }))
    .unwrap();
    let goal = GoalRecord::create(
        "goal:ten-progress",
        "write one note per turn, then the marker",
        &harness.config().workspace_id,
        "config:goal-product",
        acceptance,
        GoalBudget::default(),
        true,
    )
    .unwrap();
    GoalService::new(harness.store().clone())
        .save(goal.clone(), None, "mutation:create-ten")
        .unwrap();
    let settled = tokio::time::timeout(
        Duration::from_secs(120),
        harness.run_goal(
            &goal.goal_id,
            harness.instance_identity(),
            pet_kernel::CancelToken::new(),
        ),
    )
    .await
    .expect("ten progressing turns must not be capped or stalled")
    .expect("goal run");
    assert_eq!(
        settled.status,
        GoalStatus::Completed,
        "{}",
        settled.next_action
    );
    assert_eq!(settled.consumed_turns.len(), 10, "ten turns ran");
    assert_eq!(
        settled.idle_turns, 0,
        "every turn changed the workspace: {:?}",
        settled.progress_window
    );
    assert_eq!(
        provider.call_count(),
        20,
        "one write and one answer per turn, no extra turn"
    );
    let _ = std::fs::remove_dir_all(&root);
}
