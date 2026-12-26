//! Goal product semantics: no implicit ceiling, autonomous open goals, the tools a goal
//! turn may use, completion claims that are not negations, and a workspace digest that a
//! real repository can afford.

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use serde_json::json;

use pet_harness::goals::fold::ContinuationAttempt;
use pet_harness::goals::{
    AcceptanceSpec, GoalBudget, GoalDecision, GoalRecord, GoalService, GoalStatus, HarnessGoalPort,
    Independence, TurnObservation,
};
use pet_harness::{run_one_shot, ApprovalPolicy, Harness, HarnessConfig, HOST_CONTEXT_VERSION};
use pet_kernel::ports::PermissionMode;
use pet_loop::{ApprovalDecision, NullDisplay, ScriptedBroker, SharedSteering, TurnControl};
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
    config: HarnessConfig,
    harness: Arc<Harness>,
}

impl Fixture {
    fn new(label: &str, turns: Vec<ScriptedTurn>) -> Fixture {
        Fixture::with_config(label, turns, |_| {})
    }

    /// The same fixture with the launch declaration applied before the harness opens — the
    /// only moment at which the operator's switches can change what a turn is handed.
    fn with_config(
        label: &str,
        turns: Vec<ScriptedTurn>,
        tweak: impl FnOnce(&mut HarnessConfig),
    ) -> Fixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        let provider = Arc::new(ScriptedProvider::new(Script::new(turns)));
        let mut config = HarnessConfig::new(root.join("store"), &workspace);
        config.profile_id = "profile:goal-product".into();
        config.workspace_id = "workspace:goal-product".into();
        tweak(&mut config);
        let harness = Arc::new(
            Harness::open(config.clone())
                .expect("the harness opens")
                .with_provider(provider.clone()),
        );
        Fixture {
            root,
            provider,
            config,
            harness,
        }
    }

    /// Closes this process's handle on the store and opens it again — the restart a person
    /// makes by quitting and relaunching, which is the only thing that runs the reconcile pass.
    /// A held `Harness` is a held store lease, so the open is retried until the lease lands.
    fn reopen(self) -> Fixture {
        let Fixture {
            root,
            provider,
            config,
            harness,
        } = self;
        drop(harness);
        let deadline = std::time::Instant::now() + Duration::from_secs(10);
        loop {
            match Harness::open(config.clone()) {
                Ok(opened) => {
                    return Fixture {
                        root,
                        provider: provider.clone(),
                        config,
                        harness: Arc::new(opened.with_provider(provider)),
                    };
                }
                Err(_) if std::time::Instant::now() < deadline => {
                    std::thread::sleep(Duration::from_millis(50));
                }
                Err(error) => panic!("the store never reopened: {error}"),
            }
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

    /// One ordinary user turn over the CLI-shaped transport: its content is the request, so
    /// a `basis` can be audited against it without the host's background in the way.
    async fn run_turn(&self, turn: &str, submission: &str, text: &str) {
        self.harness
            .run_once(
                self.harness.instance_identity().with_turn(turn),
                submission,
                &json!({"text": text}),
                TurnControl {
                    cancel: pet_kernel::CancelToken::new(),
                    display: Arc::new(NullDisplay),
                    approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                    steering: Arc::new(SharedSteering::new()),
                },
            )
            .await
            .expect("the turn runs");
    }

    fn tool_texts(&self) -> Vec<String> {
        self.provider
            .last_request()
            .expect("the provider was called")
            .messages
            .iter()
            .filter(|message| message.role == pet_kernel::ports::Role::Tool)
            .map(|message| message.text.clone())
            .collect()
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

/// A request whose meaning lives in two terms — the data and the report — plus one command
/// ("keep going until it is right"). A basis only has to keep those terms to be grounded.
const REPORT_REQUEST: &str = "帮我把这堆 CSV 数据清理干净，然后一直改到报告看起来没问题为止。";

fn create_tool_call(basis: &str) -> ScriptedToolCall {
    ScriptedToolCall {
        name: "goal.create".into(),
        arguments: json!({
            "objective": "清理 CSV 数据并把报告改到没问题",
            "basis": basis,
            "criteria": [{
                "id": "review",
                "statement": "用户确认报告已完成",
                "kind": "manual",
                "required": true,
                "evidence": {},
                "independence": "user_attested"
            }]
        }),
        delay_ms: None,
    }
}

fn create_turn(basis: &str) -> ScriptedTurn {
    ScriptedTurn::tool_use(vec![create_tool_call(basis)])
}

/// A turn fixture in the mode a person's UI runs in: `goal.create` is not a side effect the
/// non-interactive default would allow, and these cases are about its audit, not its gate.
fn turn_fixture(label: &str, turns: Vec<ScriptedTurn>) -> Fixture {
    Fixture::with_config(label, turns, |config| {
        config.loop_config.mode = PermissionMode::Interactive;
        config.loop_config.interactive = true;
        config.loop_config.ui_available = true;
    })
}

async fn run_create(label: &str, basis: &str) -> Fixture {
    let fixture = turn_fixture(
        label,
        vec![create_turn(basis), ScriptedTurn::text("started")],
    );
    fixture
        .run_turn("turn:create", "submission:create", REPORT_REQUEST)
        .await;
    fixture
}

#[tokio::test(flavor = "multi_thread")]
async fn a_verbatim_basis_still_creates_the_goal() {
    let fixture = run_create("basis-verbatim", REPORT_REQUEST).await;
    let goals = fixture.service().list(10).expect("goals");
    assert_eq!(
        goals.len(),
        1,
        "the quote the tool has always accepted must keep working: {:#?}",
        fixture.tool_texts()
    );
    assert_eq!(goals[0].1.objective, REPORT_REQUEST);
    fixture.cleanup();
}

/// The turn that created the goal is its first goal turn: the objective the model recorded is
/// a live block on the session branch immediately, so the requests that follow in the same
/// turn (and a compaction later in it) restate it verbatim without waiting for a continuation.
#[tokio::test(flavor = "multi_thread")]
async fn a_model_created_goal_writes_the_live_block_in_the_creating_turn() {
    let fixture = run_create("model-goal-live-block", REPORT_REQUEST).await;
    let goals = fixture.service().list(10).expect("goals");
    assert_eq!(goals.len(), 1, "goal.create still creates one goal");
    let block = newest_block(&fixture, pet_context::LIVE_KEY_GOAL)
        .expect("goal.create must record the objective as a live block on the session branch");
    assert_eq!(
        block.value, REPORT_REQUEST,
        "the block restates the objective verbatim"
    );
    assert!(
        block.revision >= 1,
        "the block carries the revision it was written for"
    );
    assert!(!block.retired, "an active goal's block is not withdrawn");
    fixture.cleanup();
}

/// A task can dictate both sentences: `objective` is the requirement verbatim and `basis`
/// is the sentence that grounds it. Storing `basis` in `objective` unconditionally turned
/// the requirement into the card's subtitle and ran the goal on the grounding sentence;
/// CTX-01 r3b stored exactly that inversion. A verbatim objective cannot be a model's gloss,
/// so it stays the goal, and the audited basis is kept beside it.
#[tokio::test(flavor = "multi_thread")]
async fn a_verbatim_objective_stays_the_goal_and_the_basis_is_kept_beside_it() {
    use pet_harness::goals::GoalService;
    use pet_rpc::GoalPort;

    const REQUEST: &str = "格式先说死：每行三段，关键词全小写。开工前先 goal.create：\
                           objective 逐字用上面那句格式要求，basis 引我这句「先把格式说死再开工」。";
    const OBJECTIVE: &str = "每行三段，关键词全小写。";
    const BASIS: &str = "先把格式说死再开工";

    let fixture = turn_fixture(
        "verbatim-objective",
        vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "goal.create".into(),
                arguments: json!({
                    "objective": OBJECTIVE,
                    "basis": BASIS,
                    "criteria": [{
                        "id": "review",
                        "statement": "用户确认格式已落实",
                        "kind": "manual",
                        "required": true,
                        "evidence": {},
                        "independence": "user_attested"
                    }]
                }),
                delay_ms: None,
            }]),
            ScriptedTurn::text("started"),
        ],
    );
    fixture
        .run_turn(
            "turn:verbatim-objective",
            "submission:verbatim-objective",
            REQUEST,
        )
        .await;

    let rows = fixture.service().list(10).expect("goals");
    assert_eq!(rows.len(), 1, "{:#?}", fixture.tool_texts());
    let (_, goal) = GoalService::new(fixture.harness.store().clone())
        .read(&rows[0].1.goal_id)
        .unwrap()
        .expect("the goal was created");
    assert_eq!(
        goal.objective, OBJECTIVE,
        "the verbatim requirement is the goal, not the grounding sentence"
    );
    assert_eq!(
        goal.objective_label.as_deref(),
        Some(BASIS),
        "the grounding sentence is kept beside the goal, as the subtitle"
    );
    assert_eq!(goal.basis.as_deref(), Some(BASIS));

    let port = HarnessGoalPort::new(
        fixture.harness.store().clone(),
        &fixture.harness.config().workspace_id,
        "config:goal-product",
    )
    .with_harness(fixture.harness.as_ref().clone());
    let card = port.read(&json!({"goalId": rows[0].1.goal_id})).unwrap();
    assert_eq!(card["objective"], OBJECTIVE, "{card}");
    assert_eq!(card["objectiveLabel"], BASIS, "{card}");
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_restated_basis_that_keeps_the_requests_terms_creates_the_goal() {
    // The five-turn failure in the real-work evaluation: the model restates what it
    // understood instead of copying the paragraph. The restatement keeps both terms and
    // drops only particles, so it is grounded.
    let basis = "清理 CSV 数据，修改报告直到没问题。";
    let fixture = run_create("basis-restated", basis).await;
    let goals = fixture.service().list(10).expect("goals");
    assert_eq!(
        goals.len(),
        1,
        "a restatement that keeps the request's terms must be accepted: {:#?}",
        fixture.tool_texts()
    );
    assert_eq!(goals[0].1.objective, basis);
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_basis_that_invents_a_deliverable_is_refused_and_names_it() {
    let fixture = run_create("basis-invented", "整理年度预算，核对发票").await;
    assert!(
        fixture.service().list(10).expect("goals").is_empty(),
        "an invented deliverable must not become a goal"
    );
    let refusal = fixture.tool_texts().join("\n");
    assert!(refusal.contains("basis"), "{refusal}");
    for term in ["年度", "预算", "发票"] {
        assert!(
            refusal.contains(term),
            "the refusal has to tell the model which term the request never said \
             ({term}): {refusal}"
        );
    }
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn an_empty_basis_is_refused_and_creates_nothing() {
    let fixture = run_create("basis-empty", " ").await;
    assert!(fixture.service().list(10).expect("goals").is_empty());
    let refusal = fixture.tool_texts().join("\n");
    assert!(refusal.contains("basis"), "{refusal}");
    fixture.cleanup();
}

/// The task file a `run` cell submits is the request, so a UI turn with no host layers
/// has its own words available for the goal tool to audit against.
///
/// The matrix cell submitted exactly this shape — `sourceKind: "ui"`, `text`, no `context`
/// — and every `goal.create` in it was refused for "no original user text", four to eight
/// times per cell, while the refusal read like a bad quote and sent the model back to
/// retry. The text is the person's words here; admission has to say so.
#[tokio::test(flavor = "multi_thread")]
async fn a_one_shot_ui_run_creates_the_goal_from_the_submitted_text() {
    let root = temp_root("ui-one-shot-create");
    let workspace = root.join("workspace");
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.profile_id = "profile:goal-product".into();
    config.workspace_id = "workspace:goal-product".into();
    config.loop_config.mode = PermissionMode::Interactive;
    config.loop_config.interactive = true;
    config.loop_config.ui_available = true;
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        create_turn(REPORT_REQUEST),
        ScriptedTurn::text("started"),
    ])));
    let _report = run_one_shot(
        config.clone(),
        json!({"sourceKind": "ui", "text": REPORT_REQUEST}),
        provider,
        ApprovalPolicy::Allow,
    )
    .await
    .expect("the one-shot run ends in a turn");
    let harness = Harness::open(config).expect("the store reopens after the run");
    let goals = GoalService::new(harness.store().clone())
        .list(10)
        .expect("goals");
    assert_eq!(
        goals.len(),
        1,
        "the submitted text is this turn's user text, so the basis quotes it"
    );
    assert_eq!(goals[0].1.objective, REPORT_REQUEST);
    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

/// Where the original is not provable, the refusal says that — not "your basis quotes
/// something the user never said", which is what made the model retry the same call.
#[tokio::test(flavor = "multi_thread")]
async fn a_ui_turn_without_a_provable_original_is_refused_as_missing_text() {
    let flattened = format!(
        "【助手上下文】\n\n【对话历史】\n\n[assistant] 上一轮答复\n\n【本轮请求】\n\n{REPORT_REQUEST}"
    );
    for (label, payload) in [
        // Host layers, no declaration of which part is the request.
        (
            "ui-layers-no-original",
            json!({
                "sourceKind": "ui",
                "text": flattened,
                "context": {
                    "version": HOST_CONTEXT_VERSION,
                    "history": "[assistant] 上一轮答复",
                    "user": REPORT_REQUEST
                }
            }),
        ),
        // A pre-H0 host that submitted the whole surface as one string.
        (
            "ui-flattened-surface",
            json!({"sourceKind": "ui", "text": flattened}),
        ),
    ] {
        let fixture = turn_fixture(
            label,
            vec![create_turn(REPORT_REQUEST), ScriptedTurn::text("ok")],
        );
        fixture
            .harness
            .run_once(
                fixture
                    .harness
                    .instance_identity()
                    .with_turn("turn:no-original"),
                "submission:no-original",
                &payload,
                TurnControl {
                    cancel: pet_kernel::CancelToken::new(),
                    display: Arc::new(NullDisplay),
                    approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                    steering: Arc::new(SharedSteering::new()),
                },
            )
            .await
            .expect("the turn itself still runs");
        assert!(
            fixture.service().list(10).expect("goals").is_empty(),
            "{label}: nothing checkable may authorize a goal"
        );
        let refusal = fixture.tool_texts().join("\n");
        assert!(
            refusal.contains("offers no original user text"),
            "{label}: the refusal has to name the missing text: {refusal}"
        );
        assert!(
            !refusal.contains("never says"),
            "{label}: nothing was compared, so no term may be called ungrounded: {refusal}"
        );
        fixture.cleanup();
    }
}

/// The counterpart: the derived original is still audited, and an invented deliverable is
/// refused by name. Deriving the text must not turn the audit into a formality.
#[tokio::test(flavor = "multi_thread")]
async fn a_one_shot_ui_run_still_refuses_an_invented_deliverable() {
    let fixture = turn_fixture(
        "ui-one-shot-invented",
        vec![
            create_turn("整理年度预算，核对发票"),
            ScriptedTurn::text("ok"),
        ],
    );
    fixture
        .harness
        .run_once(
            fixture
                .harness
                .instance_identity()
                .with_turn("turn:invented"),
            "submission:invented",
            &json!({"sourceKind": "ui", "text": REPORT_REQUEST}),
            TurnControl {
                cancel: pet_kernel::CancelToken::new(),
                display: Arc::new(NullDisplay),
                approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                steering: Arc::new(SharedSteering::new()),
            },
        )
        .await
        .expect("the turn itself runs");
    assert!(
        fixture.service().list(10).expect("goals").is_empty(),
        "an invented deliverable must not become a goal"
    );
    let refusal = fixture.tool_texts().join("\n");
    for term in ["年度", "预算", "发票"] {
        assert!(
            refusal.contains(term),
            "the refusal has to name what the submitted text never said ({term}): {refusal}"
        );
    }
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn retrying_the_same_create_in_one_turn_keeps_one_goal() {
    let fixture = turn_fixture(
        "basis-retry",
        vec![
            ScriptedTurn::tool_use(vec![
                create_tool_call(REPORT_REQUEST),
                create_tool_call(REPORT_REQUEST),
            ]),
            ScriptedTurn::text("started"),
        ],
    );
    fixture
        .run_turn("turn:retry", "submission:retry", REPORT_REQUEST)
        .await;
    let goals = fixture.service().list(10).expect("goals");
    assert_eq!(
        goals.len(),
        1,
        "a retried create in the same turn is the same commitment, not a second goal"
    );
    let id = goals[0].1.goal_id.as_str();
    let answers = fixture
        .tool_texts()
        .iter()
        .filter(|text| text.contains(id))
        .count();
    assert_eq!(
        answers,
        2,
        "both calls have to name the one goal they created: {:#?}",
        fixture.tool_texts()
    );
    fixture.cleanup();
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
async fn a_goal_continuation_with_every_tool_off_offers_no_goal_tool() {
    let fixture = Fixture::with_config(
        "goal-tools-off",
        vec![ScriptedTurn::text("DONE")],
        |config| {
            // The user switched the tools capability off before this process started.
            config
                .policy
                .apply_host_declaration(Some(r#"{"tools": true, "write": false, "exec": false}"#));
        },
    );
    let goal = fixture.save_goal("goal:tools-off", GoalBudget::default());
    let _ = fixture.run_goal(&goal.goal_id).await;
    let request = fixture.provider.last_request().expect("the goal turn ran");
    let names: Vec<&str> = request
        .tools
        .iter()
        .map(|tool| tool.name.as_str())
        .collect();
    assert!(
        !names.iter().any(|name| name.starts_with("goal.")),
        "with every tool switched off a goal continuation must not be handed goal tools: \
         {names:?}"
    );
    // The offered list is empty under the switch either way, so the table's other projection
    // is the one that shows the leak: every registered tool is named as withheld, and a goal
    // declaration that should not be in the table at all would be named here.
    let system: String = request
        .messages
        .iter()
        .filter(|message| message.role == pet_kernel::ports::Role::System)
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n");
    let denied = system
        .lines()
        .find(|line| line.to_lowercase().contains("operator denied"))
        .unwrap_or_else(|| panic!("the snapshot has no denied line:\n{system}"));
    assert!(
        !denied.contains("goal."),
        "the goal continuation's table must not carry goal tools when every tool is \
         switched off, so none may be named as withheld: {denied}"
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

/// The newest version of one live block key on this branch — what a request would render.
fn newest_block(fixture: &Fixture, key: &str) -> Option<pet_context::LiveContextBlock> {
    let identity = fixture.harness.instance_identity();
    pet_context::LiveBlocks::from_events(
        &fixture
            .harness
            .store()
            .read_all_events(&identity.session_id, &identity.branch_id)
            .unwrap_or_default(),
    )
    .get(key)
    .cloned()
}

/// The newest version of one live block key on an arbitrary branch — what a request there renders.
fn newest_block_on(
    fixture: &Fixture,
    identity: &pet_kernel::Identity,
    key: &str,
) -> Option<pet_context::LiveContextBlock> {
    pet_context::LiveBlocks::from_events(
        &fixture
            .harness
            .store()
            .read_all_events(&identity.session_id, &identity.branch_id)
            .unwrap_or_default(),
    )
    .get(key)
    .cloned()
}

/// The event id `record_goal_blocks` writes for one key of one goal on `identity`'s branch.
///
/// Mirrors the runner's `live_event_prefix` (a `session:branch:goal` digest) so a test can plant
/// a block exactly as a goal turn would, on a branch that carries no turn row.
fn goal_block_event_id(
    identity: &pet_kernel::Identity,
    kind: &str,
    goal_id: &str,
    revision: u64,
) -> String {
    let digest = pet_kernel::canonical::sha256_digest(
        format!("{}:{}:{goal_id}", identity.session_id, identity.branch_id).as_bytes(),
    );
    let hex = digest.strip_prefix("sha256:").unwrap_or(&digest);
    format!("event:{kind}-{}-{revision}", &hex[..hex.len().min(16)])
}

fn terminal_count(fixture: &Fixture, identity: &pet_kernel::Identity) -> usize {
    fixture
        .harness
        .store()
        .read_all_events(&identity.session_id, &identity.branch_id)
        .unwrap_or_default()
        .iter()
        .filter(|event| event.category == pet_kernel::event::Category::TurnTerminal)
        .count()
}

/// Submits one goal continuation the way a person's page does — `session.submit` over the IPC
/// pipe — and answers the frame the server sent for it once the turn it started has finished.
async fn submit_goal_continuation(
    fixture: &Fixture,
    goal_id: &str,
    expected_revision: u64,
    submission: &str,
) -> serde_json::Value {
    use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};

    let identity = fixture.harness.instance_identity();
    let terminals_before = terminal_count(fixture, &identity);
    let server = fixture.harness.clone().server();
    let (client, peer) = tokio::io::duplex(65_536);
    let served = tokio::spawn(pet_rpc::server::serve_stream(server, peer));
    let (reader, mut writer) = tokio::io::split(client);
    let mut lines = BufReader::new(reader).lines();

    writer
        .write_all(
            format!(
                "{}\n",
                json!({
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
                })
            )
            .as_bytes(),
        )
        .await
        .unwrap();
    while reply_for(&mut lines, 1).await.is_none() {}

    writer
        .write_all(
            format!(
                "{}\n",
                json!({
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "session.submit",
                    "params": {
                        "identity": identity.to_value(),
                        "submission": {
                            "submissionId": submission,
                            "payload": {
                                "text": "continue the goal",
                                "sourceKind": "ui",
                                "goalContinuation": {
                                    "goalId": goal_id,
                                    "expectedRevision": expected_revision
                                }
                            }
                        }
                    }
                })
            )
            .as_bytes(),
        )
        .await
        .unwrap();
    let reply = reply_for(&mut lines, 2)
        .await
        .expect("the submission answers");

    // The turn runs detached from the frame that accepted it: the blocks are written before it
    // starts, but the assertions read a log that is no longer being appended to.
    let mut waited_ms = 0;
    while terminal_count(fixture, &identity) <= terminals_before {
        assert!(
            waited_ms < 15_000,
            "the continuation never reached a terminal: {reply}"
        );
        tokio::time::sleep(Duration::from_millis(20)).await;
        waited_ms += 20;
    }
    drop(writer);
    drop(lines);
    let _ = served.await;
    reply
}

/// The block a goal turn carries is not a scheduler privilege: the ordinary
/// `session.submit` continuation is the path a person's page takes, and the assembler reads
/// the block from the session's own branch. It used to be written only by the scheduler's
/// own `session:goal-window-*` identity, so the assembler never found it.
#[tokio::test(flavor = "multi_thread")]
async fn a_goal_continuation_writes_the_live_block_on_the_session_branch() {
    let fixture = Fixture::new("goal-live-block", vec![ScriptedTurn::text("DONE")]);
    let goal = fixture.save_goal("goal:live-block", GoalBudget::default());
    let (revision, _) = fixture.service().read(&goal.goal_id).unwrap().unwrap();

    let reply = submit_goal_continuation(
        &fixture,
        &goal.goal_id,
        revision,
        "submission:goal-live-block",
    )
    .await;
    assert!(reply.get("error").is_none(), "{reply}");

    let block = newest_block(&fixture, pet_context::LIVE_KEY_GOAL)
        .expect("the goal continuation left no live block on the session branch");
    assert_eq!(
        block.value, goal.objective,
        "the block restates the goal's objective verbatim"
    );
    fixture.cleanup();
}

/// The acceptance a goal is judged against is every criterion it names, and the page is the
/// path most goal turns take: the block it leaves behind states them all, not only the one
/// command the turn's verifier runs.
#[tokio::test(flavor = "multi_thread")]
async fn a_page_continuation_persists_every_acceptance_criterion() {
    let fixture = Fixture::new("goal-page-acceptance", vec![ScriptedTurn::text("DONE")]);
    let goal = fixture.save_acceptance(
        "goal:page-acceptance",
        json!([
            machine_check("check:first", true, 0),
            machine_check("check:second", true, 0),
            manual_criterion("manual:review"),
        ]),
        GoalBudget::default(),
    );
    let (revision, _) = fixture.service().read(&goal.goal_id).unwrap().unwrap();

    let reply = submit_goal_continuation(
        &fixture,
        &goal.goal_id,
        revision,
        "submission:goal-page-acceptance",
    )
    .await;
    assert!(reply.get("error").is_none(), "{reply}");

    let block = newest_block(&fixture, pet_context::LIVE_KEY_CONSTRAINTS).expect(
        "the page continuation records the acceptance it is judged against on the session branch",
    );
    for needle in [
        "check:first",
        "check:second",
        "manual:review",
        "check:first runs",
        "check:second runs",
    ] {
        assert!(
            block.value.contains(needle),
            "the block states every criterion, not only the one the verifier runs: {}",
            block.value
        );
    }
    assert!(!block.retired, "the acceptance is not withdrawn");
    assert!(
        block.revision >= 1,
        "recorded, so it outranks a derived block"
    );
    fixture.cleanup();
}

/// A scheduler window is the other way a goal turn begins. It carries no verification of its
/// own, so without a recorded block the round reads no criterion at all.
#[tokio::test(flavor = "multi_thread")]
async fn a_scheduler_window_persists_every_acceptance_criterion() {
    let fixture = Fixture::new("goal-window-acceptance", vec![ScriptedTurn::text("DONE")]);
    let goal = fixture.save_acceptance(
        "goal:window-acceptance",
        json!([
            machine_check("check:alpha", true, 0),
            machine_check("check:beta", true, 0),
            manual_criterion("manual:signoff"),
        ]),
        GoalBudget::default(),
    );
    let identity = fixture.harness.instance_identity();

    let record = fixture
        .harness
        .submit_goal_window(
            &goal.goal_id,
            "2026-12-14T09-00",
            identity,
            pet_kernel::CancelToken::new(),
        )
        .await
        .expect("the window is delivered");
    assert!(
        record
            .delivered_windows
            .iter()
            .any(|seen| seen == "2026-12-14T09-00"),
        "{:?}",
        record.delivered_windows
    );

    let block = newest_block(&fixture, pet_context::LIVE_KEY_CONSTRAINTS).expect(
        "the window turn records the acceptance it is judged against on the session branch",
    );
    for needle in [
        "check:alpha",
        "check:beta",
        "manual:signoff",
        "check:alpha runs",
        "check:beta runs",
    ] {
        assert!(
            block.value.contains(needle),
            "the block states every criterion, not only the one the verifier runs: {}",
            block.value
        );
    }
    assert!(
        block.revision >= 1,
        "recorded, so it outranks a derived block"
    );
    fixture.cleanup();
}

/// The system head of the last real provider request.
fn system_text(fixture: &Fixture) -> String {
    fixture
        .provider
        .last_request()
        .expect("the provider was called")
        .messages
        .iter()
        .filter(|message| message.role == pet_kernel::ports::Role::System)
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n")
}

/// The trailing user background message of the last real provider request — where live
/// blocks are rendered now that they stay out of the system head.
fn live_background_text(fixture: &Fixture) -> String {
    fixture
        .provider
        .last_request()
        .expect("the provider was called")
        .messages
        .iter()
        .filter(|message| {
            message.role == pet_kernel::ports::Role::User
                && (message.text.contains(pet_context::LIVE_BACKGROUND_NOTE)
                    || message.text.contains(pet_context::LIVE_BLOCK_MARKER))
        })
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n")
}

/// The next request after an ended goal must not re-state that goal or its acceptance.
///
/// Background messages are anchored where they were first dispatched, so an earlier request's
/// statement stays in history; an ended goal is superseded by an appended retirement notice.
/// The active block must never be stated again after that notice.
fn assert_next_request_states_no_goal(fixture: &Fixture, goal: &GoalRecord) {
    let system = system_text(fixture);
    let background = live_background_text(fixture);
    let stated = format!("{system}\n{background}");
    let mut last_retired_end = 0;
    for key in [
        pet_context::LIVE_KEY_GOAL,
        pet_context::LIVE_KEY_CONSTRAINTS,
    ] {
        let active = format!("{} {key} (revision", pet_context::LIVE_BLOCK_MARKER);
        let retired = format!(
            "{} {key} retired; disregard previous versions",
            pet_context::LIVE_BLOCK_MARKER
        );
        assert!(
            !system.contains(&format!("{} {key}", pet_context::LIVE_BLOCK_MARKER)),
            "the ended goal's {key} entered the system head: {system}"
        );
        if let Some(last_active) = stated.rfind(&active) {
            let retired_at = stated.find(&retired).unwrap_or_else(|| {
                panic!(
                    "the ended goal's {key} was dispatched earlier and has no retirement notice: \
                     {stated}"
                )
            });
            assert!(
                retired_at > last_active,
                "the retirement notice for {key} follows its last active statement: {stated}"
            );
            let after = &stated[retired_at + retired.len()..];
            assert!(
                !after.contains(&active),
                "the ended goal's {key} is re-stated after it retired: {stated}"
            );
            last_retired_end = last_retired_end.max(retired_at + retired.len());
        }
    }
    if last_retired_end > 0 {
        let tail = &stated[last_retired_end..];
        assert!(
            !tail.contains(&goal.objective),
            "the objective of an ended goal is re-stated after retirement: {stated}"
        );
        for criterion in &goal.acceptance.criteria {
            assert!(
                !tail.contains(&criterion.id),
                "criterion {} of an ended goal is re-stated after retirement: {stated}",
                criterion.id
            );
        }
    }
}

/// Polls the record until the judgement that follows a finished turn has saved its status.
async fn wait_for_status(fixture: &Fixture, goal_id: &str, wanted: GoalStatus) -> GoalRecord {
    let mut waited_ms = 0;
    loop {
        let (_, goal) = fixture
            .service()
            .read(goal_id)
            .expect("goal read")
            .expect("goal exists");
        if goal.status == wanted {
            return goal;
        }
        assert!(
            waited_ms < 15_000,
            "the goal never reached {wanted:?}: {goal:?}"
        );
        tokio::time::sleep(Duration::from_millis(20)).await;
        waited_ms += 20;
    }
}

/// The page's own completion path: the continuation is judged, the goal completes, and the
/// blocks it put in front of every request are withdrawn before the next request is built.
#[tokio::test(flavor = "multi_thread")]
async fn a_page_completion_retires_the_blocks_the_next_request_would_state() {
    let fixture = Fixture::new(
        "goal-page-retire",
        vec![
            ScriptedTurn::text("DONE"),
            ScriptedTurn::text("another task"),
        ],
    );
    let goal = fixture.save_acceptance(
        "goal:page-retire",
        json!([machine_check("check:page-retire", true, 0)]),
        GoalBudget::default(),
    );
    let (revision, _) = fixture.service().read(&goal.goal_id).unwrap().unwrap();
    let reply = submit_goal_continuation(
        &fixture,
        &goal.goal_id,
        revision,
        "submission:goal-page-retire",
    )
    .await;
    assert!(reply.get("error").is_none(), "{reply}");

    let settled = wait_for_status(&fixture, &goal.goal_id, GoalStatus::Completed).await;
    assert!(
        settled.uncovered.is_empty(),
        "every required criterion is covered: {:?}",
        settled.uncovered
    );
    // The status is saved before the two block withdrawals, so status alone does not say the
    // second block is retired yet. Poll with a bound for both withdrawals rather than reading
    // between the two independent appends.
    let keys = [
        pet_context::LIVE_KEY_GOAL,
        pet_context::LIVE_KEY_CONSTRAINTS,
    ];
    let mut waited_ms = 0;
    loop {
        let pending: Vec<&str> = keys
            .iter()
            .copied()
            .filter(|key| !newest_block(&fixture, key).is_some_and(|block| block.retired))
            .collect();
        if pending.is_empty() {
            break;
        }
        assert!(
            waited_ms < 15_000,
            "the completed goal's blocks were never withdrawn: {pending:?}"
        );
        tokio::time::sleep(Duration::from_millis(20)).await;
        waited_ms += 20;
    }
    for key in keys {
        let block = newest_block(&fixture, key).expect("the continuation wrote the block");
        assert!(block.retired, "{key} is withdrawn with the goal");
    }

    fixture
        .run_turn(
            "turn:page-after",
            "submission:page-after",
            "do something else",
        )
        .await;
    assert_next_request_states_no_goal(&fixture, &goal);
    fixture.cleanup();
}

/// The scheduler's completion path ends the same way: the fold saves the status, the blocks
/// are withdrawn, and the next request no longer states the finished goal.
#[tokio::test(flavor = "multi_thread")]
async fn a_scheduler_completion_retires_the_blocks_the_next_request_would_state() {
    let fixture = Fixture::new(
        "goal-scheduler-retire",
        vec![
            ScriptedTurn::text("DONE"),
            ScriptedTurn::text("another task"),
        ],
    );
    let goal = fixture.save_acceptance(
        "goal:scheduler-retire",
        json!([machine_check("check:scheduler-retire", true, 0)]),
        GoalBudget::default(),
    );

    let settled = fixture.run_goal(&goal.goal_id).await;
    assert_eq!(
        settled.status,
        GoalStatus::Completed,
        "{}",
        settled.next_action
    );
    for key in [
        pet_context::LIVE_KEY_GOAL,
        pet_context::LIVE_KEY_CONSTRAINTS,
    ] {
        let block = newest_block(&fixture, key).expect("the scheduler wrote the block");
        assert!(block.retired, "{key} is withdrawn with the goal");
    }

    fixture
        .run_turn(
            "turn:scheduler-after",
            "submission:scheduler-after",
            "do something else",
        )
        .await;
    assert_next_request_states_no_goal(&fixture, &goal);
    fixture.cleanup();
}

/// A goal `goal.create` made: the model asked for this work, so `goal.update` may close it
/// from an ordinary turn.
fn save_model_goal(fixture: &Fixture, id: &str, budget: GoalBudget) -> GoalRecord {
    let mut goal = fixture.save_goal(id, budget);
    goal.created_by = Some(pet_harness::goals::fold::GoalCreator::Model);
    let (revision, _) = fixture
        .service()
        .read(&goal.goal_id)
        .expect("read")
        .expect("goal");
    fixture
        .service()
        .save(goal.clone(), Some(revision), "mutation:model-create")
        .expect("save");
    goal
}

/// The model's own `goal.update(clear)` is an end like any other: the goal it closes is no
/// longer re-stated to the next request. Asserted on the real provider request, because a
/// withdrawn record and a request that still renders it are different failures.
#[tokio::test(flavor = "multi_thread")]
async fn a_cancelled_goal_stops_stating_its_blocks_to_the_next_request() {
    // `goal.update` is a side effect, and the non-interactive default refuses those; this is
    // the mode a person's UI runs in.
    let fixture = turn_fixture(
        "goal-cancel-retire",
        vec![
            ScriptedTurn::text("DONE"),
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "goal.update".into(),
                arguments: json!({
                    "goalId": "goal:cancel-retire",
                    "status": "clear",
                    "evidence": "the user asked to stop here",
                }),
                delay_ms: None,
            }]),
            ScriptedTurn::text("closed"),
            ScriptedTurn::text("something else"),
        ],
    );
    let goal = save_model_goal(&fixture, "goal:cancel-retire", GoalBudget::default());

    let settled = fixture.run_goal(&goal.goal_id).await;
    assert_ne!(
        settled.status,
        GoalStatus::Completed,
        "{}",
        settled.next_action
    );
    let block = newest_block(&fixture, pet_context::LIVE_KEY_GOAL)
        .expect("the goal turn recorded its block");
    assert!(!block.retired, "a goal that still runs states itself");

    fixture
        .run_turn(
            "turn:cancel-goal",
            "submission:cancel-goal",
            "cancel it please",
        )
        .await;
    let (_, cancelled) = fixture
        .service()
        .read(&goal.goal_id)
        .expect("read")
        .expect("goal");
    assert_eq!(
        cancelled.status,
        GoalStatus::Cancelled,
        "{}",
        cancelled.next_action
    );
    for key in [
        pet_context::LIVE_KEY_GOAL,
        pet_context::LIVE_KEY_CONSTRAINTS,
    ] {
        let block = newest_block(&fixture, key).expect("the block is on record");
        assert!(block.retired, "{key} is withdrawn with the cancelled goal");
    }

    fixture
        .run_turn(
            "turn:after-cancel",
            "submission:after-cancel",
            "do something else",
        )
        .await;
    assert_next_request_states_no_goal(&fixture, &goal);
    fixture.cleanup();
}

/// A judgement saves the status first and withdraws the blocks second. A process that dies in
/// between leaves a finished goal that every later request still re-states, and the restart
/// pass is the only thing that runs afterwards — so it repairs exactly that. The goal's own
/// turn rows name the branch, and the next real request states nothing.
#[tokio::test(flavor = "multi_thread")]
async fn a_goal_that_ended_without_its_withdrawal_is_withdrawn_on_reopen() {
    let fixture = Fixture::new(
        "goal-reopen-retire",
        vec![
            ScriptedTurn::text("DONE"),
            ScriptedTurn::text("another task"),
        ],
    );
    let goal = fixture.save_goal("goal:reopen-retire", GoalBudget::default());
    let settled = fixture.run_goal(&goal.goal_id).await;
    assert_ne!(
        settled.status,
        GoalStatus::Completed,
        "{}",
        settled.next_action
    );
    assert!(
        !newest_block(&fixture, pet_context::LIVE_KEY_GOAL)
            .expect("the goal turn recorded its block")
            .retired,
        "the goal turn leaves its blocks live"
    );

    // The write a judgement makes first, and the one it never reached: a process that died
    // between them leaves this exact record.
    let (revision, mut ended) = fixture
        .service()
        .read(&goal.goal_id)
        .expect("read")
        .expect("goal");
    ended.status = GoalStatus::Cancelled;
    ended.last_decision = GoalDecision::Cancelled;
    ended.next_action = "cancelled by user".into();
    fixture
        .service()
        .save(ended, Some(revision), "mutation:crash-after-status")
        .expect("save");
    for key in [
        pet_context::LIVE_KEY_GOAL,
        pet_context::LIVE_KEY_CONSTRAINTS,
    ] {
        assert!(
            !newest_block(&fixture, key)
                .expect("the block is on record")
                .retired,
            "{key}: the crash left the block live"
        );
    }

    let fixture = fixture.reopen();
    for key in [
        pet_context::LIVE_KEY_GOAL,
        pet_context::LIVE_KEY_CONSTRAINTS,
    ] {
        let block = newest_block(&fixture, key).expect("the branch keeps its records");
        assert!(
            block.retired,
            "{key}: the restart pass withdrew the block the crash left"
        );
    }
    fixture
        .run_turn(
            "turn:after-reopen",
            "submission:after-reopen",
            "do something else",
        )
        .await;
    assert_next_request_states_no_goal(&fixture, &goal);
    fixture.cleanup();
}

/// A block is written before its turn row commits, so a crash in that window leaves a terminal
/// goal's block on a branch none of the goal's turns name. The restart pass has to find that
/// branch from the block event itself — its (session, branch) is the fact — and withdraw there
/// too, or the finished goal is re-stated on that branch on every request, across every restart.
#[tokio::test(flavor = "multi_thread")]
async fn a_terminal_block_on_a_turn_row_less_branch_is_withdrawn_on_reopen() {
    let fixture = Fixture::new(
        "goal-reopen-turnless-branch",
        vec![
            ScriptedTurn::text("DONE"),
            ScriptedTurn::text("another task"),
            ScriptedTurn::text("branch b answers"),
        ],
    );
    let goal = fixture.save_goal("goal:reopen-turnless", GoalBudget::default());
    // The instance branch carries a real turn row and its live blocks.
    fixture.run_goal(&goal.goal_id).await;

    // A second branch states the same goal's blocks but has no turn row for it — exactly the
    // state a crash between `record_goal_blocks` and `save_with_turn_start` leaves behind. The
    // block ids are the ones `record_goal_blocks` writes, so this is the goal's own record.
    let mut second = fixture.harness.instance_identity();
    second.branch_id = "branch:second".into();
    for (key, kind) in [
        (pet_context::LIVE_KEY_GOAL, "live-goal"),
        (pet_context::LIVE_KEY_CONSTRAINTS, "live-constraint"),
    ] {
        let block = pet_context::LiveContextBlock {
            key: key.to_string(),
            value: format!("{key} on the turn-row-less branch"),
            source_event_id: String::new(),
            source_sequence: 0,
            revision: 1,
            retired: false,
        };
        fixture
            .harness
            .store()
            .append_events(vec![pet_store::NewEvent::new(
                goal_block_event_id(&second, kind, &goal.goal_id, 1),
                pet_kernel::event::Category::LiveContextBlock,
                &second,
                block.payload(),
            )])
            .expect("second-branch block");
    }
    for key in [
        pet_context::LIVE_KEY_GOAL,
        pet_context::LIVE_KEY_CONSTRAINTS,
    ] {
        assert!(
            !newest_block_on(&fixture, &second, key)
                .expect("the second branch states the block")
                .retired,
            "{key}: the crash left the block live on the turn-row-less branch"
        );
    }

    // The write a judgement makes first, and the one it never reached.
    let (revision, mut ended) = fixture
        .service()
        .read(&goal.goal_id)
        .expect("read")
        .expect("goal");
    ended.status = GoalStatus::Cancelled;
    ended.last_decision = GoalDecision::Cancelled;
    ended.next_action = "cancelled by user".into();
    fixture
        .service()
        .save(ended, Some(revision), "mutation:crash-after-status")
        .expect("save");

    let fixture = fixture.reopen();

    // Both branches withdraw: the turn-row branch as before, and the turn-row-less branch that
    // only the block events name.
    let instance = fixture.harness.instance_identity();
    for identity in [&instance, &second] {
        for key in [
            pet_context::LIVE_KEY_GOAL,
            pet_context::LIVE_KEY_CONSTRAINTS,
        ] {
            let block =
                newest_block_on(&fixture, identity, key).expect("the branch keeps its records");
            assert!(
                block.retired,
                "{key}: the restart pass withdrew the block on {}",
                identity.branch_id
            );
        }
    }

    // The next real request on the second branch states neither the goal nor its acceptance.
    fixture
        .harness
        .run_once(
            second.with_turn("turn:second-branch"),
            "submission:second-branch",
            &json!({"text": "continue"}),
            TurnControl {
                cancel: pet_kernel::CancelToken::new(),
                display: Arc::new(NullDisplay),
                approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                steering: Arc::new(SharedSteering::new()),
            },
        )
        .await
        .expect("the second branch runs a turn");
    assert_next_request_states_no_goal(&fixture, &goal);
    fixture.cleanup();
}

/// A record the previous build wrote carries a branch-blind id
/// (`event:live-goal-{goal suffix}-{revision}`). Its block states the same fact, so the
/// withdrawal has to recognise it — an ownership test that only knew this build's stem would
/// leave a finished goal re-stated forever, which is the bug the block was meant to prevent.
#[tokio::test(flavor = "multi_thread")]
async fn a_legacy_block_is_withdrawn_when_the_restarted_store_reconciles() {
    let fixture = Fixture::new(
        "goal-reopen-legacy",
        vec![
            ScriptedTurn::text("DONE"),
            ScriptedTurn::text("another task"),
        ],
    );
    let goal = fixture.save_goal("goal:reopen-legacy", GoalBudget::default());
    fixture.run_goal(&goal.goal_id).await;
    let identity = fixture.harness.instance_identity();

    // An older build's records, at a revision above the one this build wrote, so they are the
    // newest version of both keys — the state a store upgraded from that build is in.
    let suffix = goal
        .goal_id
        .split_once(':')
        .map(|(_, rest)| rest.to_string())
        .unwrap_or_else(|| goal.goal_id.clone());
    for (key, kind) in [
        (pet_context::LIVE_KEY_GOAL, "live-goal"),
        (pet_context::LIVE_KEY_CONSTRAINTS, "live-constraint"),
    ] {
        let current = newest_block(&fixture, key).expect("the goal turn recorded its block");
        let block = pet_context::LiveContextBlock {
            key: key.to_string(),
            value: current.value.clone(),
            source_event_id: String::new(),
            source_sequence: 0,
            revision: 50,
            retired: false,
        };
        fixture
            .harness
            .store()
            .append_events(vec![pet_store::NewEvent::new(
                format!("event:{kind}-{suffix}-50"),
                pet_kernel::event::Category::LiveContextBlock,
                &identity,
                block.payload(),
            )])
            .expect("legacy block");
        let block = newest_block(&fixture, key).expect("the legacy record is the newest");
        assert_eq!(block.revision, 50);
        assert!(
            !block.retired,
            "{key}: the legacy block is what the branch states"
        );
    }

    let (revision, mut ended) = fixture
        .service()
        .read(&goal.goal_id)
        .expect("read")
        .expect("goal");
    ended.status = GoalStatus::Cancelled;
    ended.last_decision = GoalDecision::Cancelled;
    ended.next_action = "cancelled by user".into();
    fixture
        .service()
        .save(ended, Some(revision), "mutation:crash-after-status")
        .expect("save");

    let fixture = fixture.reopen();
    for key in [
        pet_context::LIVE_KEY_GOAL,
        pet_context::LIVE_KEY_CONSTRAINTS,
    ] {
        let block = newest_block(&fixture, key).expect("the branch keeps its records");
        assert!(
            block.retired,
            "{key}: the legacy record is withdrawn, not left rendering"
        );
        assert_eq!(
            block.revision, 51,
            "{key}: one revision past the legacy record"
        );
    }
    fixture
        .run_turn(
            "turn:legacy-after",
            "submission:legacy-after",
            "do something else",
        )
        .await;
    assert_next_request_states_no_goal(&fixture, &goal);
    fixture.cleanup();
}

/// A person's attestation is the other way a goal ends without a judgement. It saves the
/// record through the RPC port, and the port is where the branch being confirmed is known —
/// so it is where the withdrawal has to be written, before the next request is built.
#[tokio::test(flavor = "multi_thread")]
async fn an_attested_goal_withdraws_its_blocks_before_the_next_request() {
    let fixture = Fixture::new(
        "goal-attest-retire",
        vec![
            ScriptedTurn::text("DONE"),
            ScriptedTurn::text("another task"),
        ],
    );
    let goal = fixture.save_goal("goal:attest-retire", GoalBudget::default());
    let settled = fixture.run_goal(&goal.goal_id).await;
    assert_eq!(
        settled.status,
        GoalStatus::WaitingUser,
        "{}",
        settled.next_action
    );
    assert!(
        !newest_block(&fixture, pet_context::LIVE_KEY_GOAL)
            .expect("the goal turn recorded its block")
            .retired
    );

    let (revision, judged) = fixture
        .service()
        .read(&goal.goal_id)
        .expect("read")
        .expect("goal");
    let proof = judged
        .evidence
        .iter()
        .find(|proof| proof.criterion_id == "manual:review")
        .expect("the judged turn recorded the manual criterion");
    let identity = fixture
        .harness
        .instance_identity()
        .with_turn(judged.last_turn_id.as_deref().expect("a judged turn"));
    let card = fixture
        .port()
        .attest_manual(&json!({
            "identity": identity.to_value(),
            "goalId": goal.goal_id,
            "expectedRevision": revision,
            "criterionId": "manual:review",
            "attempt": proof.attempt,
            "workspaceDigest": proof.workspace_digest,
            "confirmationText": "I checked the report myself",
            "mutationId": "mutation:attest",
        }))
        .expect("the attestation is accepted");
    assert_eq!(card["accepted"], json!(true), "{card}");

    let (_, attested) = fixture
        .service()
        .read(&goal.goal_id)
        .expect("read")
        .expect("goal");
    assert_eq!(attested.status, GoalStatus::Completed, "{card}");
    for key in [
        pet_context::LIVE_KEY_GOAL,
        pet_context::LIVE_KEY_CONSTRAINTS,
    ] {
        let block = newest_block(&fixture, key).expect("the block is on record");
        assert!(block.retired, "{key} is withdrawn with the attested goal");
    }

    fixture
        .run_turn(
            "turn:after-attest",
            "submission:after-attest",
            "do something else",
        )
        .await;
    assert_next_request_states_no_goal(&fixture, &goal);
    fixture.cleanup();
}

/// The runner's own pre-turn stop: a person resumes a goal and cancels before the next turn is
/// bought. No turn means no judgement, so the runner is the only writer that can end it — and
/// ending it has to withdraw the blocks the earlier turns left.
#[tokio::test(flavor = "multi_thread")]
async fn a_goal_cancelled_before_its_next_turn_withdraws_its_blocks() {
    let fixture = Fixture::new(
        "goal-pre-cancel",
        vec![
            ScriptedTurn::text("DONE"),
            ScriptedTurn::text("another task"),
        ],
    );
    let goal = fixture.save_goal("goal:pre-cancel", GoalBudget::default());
    let settled = fixture.run_goal(&goal.goal_id).await;
    assert_eq!(
        settled.status,
        GoalStatus::WaitingUser,
        "{}",
        settled.next_action
    );
    let (revision, _) = fixture
        .service()
        .read(&goal.goal_id)
        .expect("read")
        .expect("goal");
    let resumed = fixture
        .port()
        .resume(&json!({
            "goalId": goal.goal_id,
            "expectedRevision": revision,
            "mutationId": "mutation:resume",
        }))
        .expect("the goal resumes");
    assert_eq!(resumed["accepted"], json!(true), "{resumed}");

    let cancel = pet_kernel::CancelToken::new();
    cancel.cancel(
        "the user stopped the goal",
        &pet_kernel::time::now_rfc3339_millis(),
    );
    let stopped = fixture
        .harness
        .run_goal(&goal.goal_id, fixture.harness.instance_identity(), cancel)
        .await
        .expect("the stop is answered");
    assert_eq!(
        stopped.status,
        GoalStatus::Cancelled,
        "{}",
        stopped.next_action
    );
    for key in [
        pet_context::LIVE_KEY_GOAL,
        pet_context::LIVE_KEY_CONSTRAINTS,
    ] {
        let block = newest_block(&fixture, key).expect("the block is on record");
        assert!(block.retired, "{key} is withdrawn with the cancelled goal");
    }

    fixture
        .run_turn(
            "turn:after-pre-cancel",
            "submission:after-pre-cancel",
            "do something else",
        )
        .await;
    assert_next_request_states_no_goal(&fixture, &goal);
    fixture.cleanup();
}

/// A continuation that finished its turn but was never judged must not lend its turn id to the
/// next delivery. The runner numbers the next turn from `consumedTurns`, so an unfolded attempt
/// made every later window mint the same id: `record_turn_start` was a no-op over the existing
/// row, and the new turn's terminal overwrote the first turn's. The delivery is refused instead,
/// with the attempt settled the way the restart pass settles it.
#[tokio::test(flavor = "multi_thread")]
async fn an_unfolded_attempt_blocks_the_goal_instead_of_lending_its_turn_id() {
    let fixture = Fixture::new("goal-unfolded-window", vec![ScriptedTurn::text("DONE")]);
    let goal = fixture.save_acceptance(
        "goal:unfolded",
        json!([machine_check("check:once", true, 0)]),
        GoalBudget::default(),
    );
    let identity = fixture.harness.instance_identity();
    // The id the runner mints for this goal's first attempt (`turn:goal-<goal>-<attempt>`).
    let turn_id = "turn:goal-unfolded-1";
    let (revision, mut record) = fixture
        .service()
        .read(&goal.goal_id)
        .unwrap()
        .expect("the goal reads");
    record.budget_spent.continuations = 1;
    record.continuation_attempts.push(ContinuationAttempt {
        turn_id: turn_id.into(),
        backoff_ms: 0,
        not_before_ms: 0,
        started_at_ms: 1,
    });
    fixture
        .service()
        .save_with_turn_start(
            record,
            Some(revision),
            "mutation:admit-unfolded",
            turn_id,
            &identity.session_id,
            &identity.branch_id,
            Some("submission:goal-window-unfolded-first"),
        )
        .expect("the reservation and its turn row commit together");
    fixture
        .harness
        .store()
        .record_turn_terminal(turn_id, "completed", "event:turn-terminal-unfolded")
        .expect("the turn reached a terminal");

    let blocked = fixture
        .harness
        .submit_goal_window(
            &goal.goal_id,
            "2026-12-14T10-00",
            identity,
            pet_kernel::CancelToken::new(),
        )
        .await
        .expect("the delivery answers");

    assert_eq!(
        blocked.status,
        GoalStatus::Blocked,
        "an unjudged attempt blocks instead of buying another turn: {}",
        blocked.next_action
    );
    assert_eq!(blocked.last_decision, GoalDecision::Blocked);
    assert!(
        blocked.next_action.contains("inspect the recorded turn"),
        "the person is told which turn to look at: {}",
        blocked.next_action
    );
    assert!(
        !blocked
            .delivered_windows
            .iter()
            .any(|seen| seen == "2026-12-14T10-00"),
        "no turn was admitted for the refused window"
    );
    let ids: Vec<&str> = blocked
        .continuation_attempts
        .iter()
        .map(|attempt| attempt.turn_id.as_str())
        .collect();
    assert_eq!(
        ids,
        vec![turn_id],
        "the unsettled attempt is settled as itself and never re-minted"
    );
    assert_eq!(blocked.consumed_turns, vec![turn_id]);
    assert!(
        fixture.provider.last_request().is_none(),
        "the refused delivery started no turn"
    );
    let row = fixture
        .harness
        .store()
        .turn(turn_id)
        .expect("the turn row reads")
        .expect("the admitted turn row is still there");
    assert_eq!(row.terminal_state.as_deref(), Some("completed"));
    assert_eq!(
        row.terminal_event_id.as_deref(),
        Some("event:turn-terminal-unfolded"),
        "the first turn's terminal was not overwritten by a second turn of the same id"
    );
    fixture.cleanup();
}

async fn reply_for(
    lines: &mut tokio::io::Lines<
        tokio::io::BufReader<tokio::io::ReadHalf<tokio::io::DuplexStream>>,
    >,
    id: u64,
) -> Option<serde_json::Value> {
    let line = tokio::time::timeout(Duration::from_secs(10), lines.next_line())
        .await
        .expect("the rpc answers")
        .expect("the connection stays open")
        .expect("a frame arrives");
    let reply: serde_json::Value = serde_json::from_str(&line).expect("the reply is JSON");
    (reply["id"] == id).then_some(reply)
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
        content_digest: String::new(),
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
        proof_source: None,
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
    let stagnation = settled.stagnation_repeats();
    assert_eq!(settled.idle_turns, stagnation);
    assert_eq!(
        settled.consumed_turns.len() as u64,
        stagnation + 1,
        "one turn discovers the state, the next {stagnation} repeat it"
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
