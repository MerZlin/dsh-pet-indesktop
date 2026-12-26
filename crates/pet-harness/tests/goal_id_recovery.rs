//! A model that mistypes a goal id has to be able to find the goal it meant.
//!
//! The real-work evaluation (`scratch-recover/REALWORK-EVAL-20261212.md` §4, F2) produced
//! this shape: the model created `goal:model-…b6e69b76`, wrote `goal.update` twice with
//! `…b6e69b76b`, and both calls answered `unknown goal`. It had no way to look the id up, no
//! way to recognise the one-character slip, and no way to stop the goal it had abandoned — so
//! the goal stayed `active` forever and the acceptance it carried never ran.
//!
//! Three facts are pinned here, all read from what the model actually saw or from the stored
//! record rather than from the harness's own account of the exchange:
//!
//! * a refused `goal.update` names the id that was meant and how to retry with it, and the
//!   retry then succeeds;
//! * `goal.list` is a declared, read-only tool that answers id, objective and status;
//! * `clear` closes a goal for good, the reason stays visible on the goal itself, and a
//!   closed goal buys no further turn.

use std::path::PathBuf;
use std::sync::Arc;

use serde_json::{json, Value};

use pet_harness::goals::{GoalDecision, GoalService, GoalStatus};
use pet_harness::{Harness, HarnessConfig};
use pet_kernel::ports::{PermissionMode, Role};
use pet_kernel::{CancelToken, Identity};
use pet_loop::{ApprovalDecision, NullDisplay, ScriptedBroker, SharedSteering, TurnControl};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};

const INTENT: &str = "Clean the CSV and keep going until the report is right.";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-goal-id-{label}-{}-{}",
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
    identity: Identity,
}

impl Fixture {
    fn new(label: &str, turns: Vec<ScriptedTurn>) -> Fixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        let provider = Arc::new(ScriptedProvider::new(Script::new(turns)));
        let mut config = HarnessConfig::new(root.join("store"), &workspace);
        config.profile_id = "profile:goal-id".into();
        config.workspace_id = "workspace:goal-id".into();
        config.artifact_verifier_exe = Some(PathBuf::from(env!("CARGO_BIN_EXE_pet-harness")));
        config.loop_config.mode = PermissionMode::Interactive;
        config.loop_config.interactive = true;
        config.loop_config.ui_available = true;
        let harness = Harness::open(config)
            .expect("the harness opens")
            .with_provider(provider.clone());
        let identity = harness.instance_identity().with_turn("turn:t1");
        Fixture {
            root,
            provider,
            harness: Arc::new(harness),
            identity,
        }
    }

    /// The same store, a fresh script. A refusal is only worth asserting if the next request
    /// is real, so the second half of a case runs against a provider that starts empty.
    fn with_provider(self, turns: Vec<ScriptedTurn>) -> Fixture {
        let provider = Arc::new(ScriptedProvider::new(Script::new(turns)));
        let harness = Arc::try_unwrap(self.harness)
            .ok()
            .expect("the fixture holds the only reference to its harness")
            .with_provider(provider.clone());
        Fixture {
            root: self.root,
            provider,
            harness: Arc::new(harness),
            identity: self.identity,
        }
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    async fn run(&self, turn: &str, submission: &str, text: &str) {
        self.harness
            .run_once(
                self.identity.clone().with_turn(turn),
                submission,
                &json!({"text": text}),
                self.control(),
            )
            .await
            .expect("the turn runs");
    }

    fn request(&self) -> pet_kernel::ports::ProviderRequest {
        self.provider
            .last_request()
            .expect("the provider was handed a request")
    }

    /// Every tool result the model was shown, in order — what the model could actually read.
    fn tool_results(&self) -> String {
        self.request()
            .messages
            .iter()
            .filter(|message| message.role == Role::Tool)
            .map(|message| message.text.clone())
            .collect::<Vec<_>>()
            .join("\n")
    }

    fn goal_id(&self) -> String {
        let mut rows = self.harness.store().goal_list(10).expect("goals");
        assert_eq!(rows.len(), 1, "the fixture creates exactly one goal");
        rows.remove(0).goal_id
    }

    fn goal(&self, id: &str) -> (u64, pet_harness::goals::GoalRecord) {
        GoalService::new(self.harness.store().clone())
            .read(id)
            .expect("the goal reads back")
            .expect("the goal exists")
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

fn create_arguments() -> Value {
    json!({
        "objective": "Deliver the cleaned CSV and the report",
        "basis": INTENT,
        "criteria": [{
            "id": "review",
            "statement": "The user approves the finished report",
            "kind": "manual",
            "required": true,
            "evidence": {},
            "independence": "user_attested"
        }]
    })
}

fn tool_call(name: &str, arguments: Value) -> ScriptedTurn {
    ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: name.into(),
        arguments,
        delay_ms: None,
    }])
}

async fn fixture_with_goal(label: &str) -> Fixture {
    let fixture = Fixture::new(
        label,
        vec![
            tool_call("goal.create", create_arguments()),
            ScriptedTurn::text("started"),
        ],
    );
    fixture.run("turn:t1", "submission:create", INTENT).await;
    assert_eq!(
        fixture.harness.store().goal_list(10).expect("goals").len(),
        1
    );
    fixture
}

#[tokio::test(flavor = "multi_thread")]
async fn a_mistyped_goal_id_names_the_goal_that_was_meant_and_the_retry_succeeds() {
    let fixture = fixture_with_goal("typo").await;
    let real = fixture.goal_id();
    let typo = format!("{real}b");

    let fixture = fixture.with_provider(vec![
        tool_call(
            "goal.update",
            json!({"goalId": typo, "status": "clear", "evidence": "closing this"}),
        ),
        ScriptedTurn::text("the id was wrong"),
    ]);
    fixture
        .run("turn:t2", "submission:typo", "Keep going.")
        .await;

    let seen = fixture.tool_results();
    let refusal = seen
        .lines()
        .find(|line| line.contains("unknown goal"))
        .unwrap_or_else(|| panic!("the mistyped id has to be refused in words: {seen}"))
        .to_string();
    assert!(
        refusal.contains(&real),
        "the refusal has to name the id that was meant, not just say the one sent was \
         unknown: {refusal}"
    );
    assert!(
        refusal.contains("goal.list"),
        "the refusal has to say how to look the id up: {refusal}"
    );
    assert!(
        refusal.to_lowercase().contains("retry"),
        "the refusal has to be something the model can act on without guessing: {refusal}"
    );

    let (_, unchanged) = fixture.goal(&real);
    assert_eq!(
        unchanged.status,
        GoalStatus::Active,
        "a refused update must not move the goal"
    );

    // The model follows its own advice: same call, the id the refusal named.
    let fixture = fixture.with_provider(vec![
        tool_call(
            "goal.update",
            json!({"goalId": real, "status": "clear", "evidence": "superseded by the revision"}),
        ),
        ScriptedTurn::text("closed"),
    ]);
    fixture
        .run("turn:t3", "submission:retry", "Keep going.")
        .await;
    let (_, closed) = fixture.goal(&real);
    assert_eq!(
        closed.status,
        GoalStatus::Cancelled,
        "the retry with the named id has to land: {:?}",
        closed.next_action
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn an_id_that_is_not_close_to_any_goal_still_says_how_to_look_it_up() {
    let fixture = fixture_with_goal("far").await;
    let fixture = fixture.with_provider(vec![
        tool_call(
            "goal.update",
            json!({"goalId": "goal:made-up-elsewhere", "status": "clear"}),
        ),
        ScriptedTurn::text("wrong workspace"),
    ]);
    fixture
        .run("turn:t2", "submission:far", "Keep going.")
        .await;

    let seen = fixture.tool_results();
    let refusal = seen
        .lines()
        .find(|line| line.contains("unknown goal"))
        .unwrap_or_else(|| panic!("a wrong id is still refused: {seen}"))
        .to_string();
    assert!(
        refusal.contains("none of their ids is close"),
        "a guess that is far from every id must not be dressed up as a candidate: {refusal}"
    );
    assert!(refusal.contains("goal.list"), "{refusal}");
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn the_model_can_list_its_goals_and_a_normal_update_still_works() {
    let fixture = fixture_with_goal("list").await;
    let real = fixture.goal_id();

    let fixture = fixture.with_provider(vec![
        tool_call("goal.list", json!({})),
        tool_call(
            "goal.update",
            json!({"goalId": real, "status": "paused", "evidence": "waiting for the user"}),
        ),
        ScriptedTurn::text("paused"),
    ]);
    fixture
        .run("turn:t2", "submission:list", "Keep going.")
        .await;

    let declared = fixture
        .request()
        .tools
        .iter()
        .find(|tool| tool.name == "goal.list")
        .cloned()
        .expect("the model has to be told it can list this workspace's goals");
    assert!(
        declared.description.to_lowercase().contains("id"),
        "a list tool the model cannot tell is about ids is the same defect: {}",
        declared.description
    );

    let seen = fixture.tool_results();
    for fact in [
        real.as_str(),
        "active",
        "Clean the CSV and keep going",
        "Deliver the cleaned CSV",
    ] {
        assert!(
            seen.contains(fact),
            "the list result has to carry {fact}: {seen}"
        );
    }

    let (_, paused) = fixture.goal(&real);
    assert_eq!(
        paused.status,
        GoalStatus::Paused,
        "an ordinary update with the right id must keep working: {:?}",
        paused.next_action
    );
    fixture.cleanup();
}

fn goal_list_tool_result(request: &pet_kernel::ports::ProviderRequest) -> Value {
    let text = request
        .messages
        .iter()
        .filter(|message| message.role == Role::Tool)
        .map(|message| message.text.as_str())
        .find(|text| text.contains("\"goals\""))
        .expect("the model saw a goal.list result");
    serde_json::from_str(text.trim())
        .unwrap_or_else(|error| panic!("goal.list body is JSON ({error}): {text}"))
}

fn assert_goal_list_description_scope(description: &str) {
    assert!(
        description.contains("goal.objective at revision 0")
            && description.contains("not Goal-service records"),
        "goal.list description must scope non-record live blocks to revision 0: {description}"
    );
    assert!(
        description.contains("goal.objective at revision >= 1")
            && description.contains("reflects a Goal-service goal"),
        "goal.list description must state recorded goal.objective reflects a Goal-service goal: {description}"
    );
    assert!(
        description.contains("Closed goals") && description.contains("after their live block retires"),
        "goal.list description must state closed goals remain listed after live block retirement: {description}"
    );
    assert!(
        !description.contains("goal.objective / goal.steering.* blocks are derived"),
        "goal.list description must not blanket-claim every live goal.objective is derived: {description}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn an_ordinary_prompt_derived_goal_and_empty_goal_list_state_one_semantics() {
    let prompt = "Summarize the weekly notes into a two-page brief.";
    let fixture = Fixture::new(
        "ordinary-goal-semantics",
        vec![
            tool_call("goal.list", json!({})),
            ScriptedTurn::text("summarized"),
        ],
    );
    fixture.run("turn:t1", "submission:ordinary", prompt).await;

    let request = fixture.request();
    let live_text = request
        .messages
        .iter()
        .map(|message| message.text.as_str())
        .find(|text| text.contains("[live context] goal.objective"))
        .expect("the ordinary prompt's goal block is still carried in live context");
    let derived_header = live_text
        .lines()
        .find(|line| line.contains("[live context] goal.objective"))
        .expect("derived goal header line");
    assert!(
        derived_header.contains("derived from the user message at sequence"),
        "derived provenance must name the user message, not a record write: {derived_header}"
    );
    assert!(
        derived_header.contains("not a Goal-service goal record"),
        "derived header must state it is not a Goal-service record: {derived_header}"
    );
    assert!(
        !derived_header.contains("written at sequence"),
        "{derived_header}"
    );
    assert!(
        live_text.contains(prompt),
        "the derived block keeps the user's original text verbatim: {live_text}"
    );

    let declared = request
        .tools
        .iter()
        .find(|tool| tool.name == "goal.list")
        .expect("goal.list stays declared and callable");
    assert!(
        declared.description.contains("Goal-service")
            && declared.description.contains("[live context]")
            && declared.description.contains("goal.create"),
        "goal.list description must separate Goal-service records from live-context restatements: {}",
        declared.description
    );
    assert_goal_list_description_scope(&declared.description);

    let result = goal_list_tool_result(&request);
    assert_eq!(result["goals"], json!([]), "{result}");
    assert_eq!(result["count"], json!(0), "{result}");
    assert_eq!(result["total"], json!(0), "{result}");
    let note = result["note"]
        .as_str()
        .expect("an empty goal.list explains what is empty alongside live-context goal blocks");
    assert!(
        note.contains("Goal-service") && note.contains("[live context]"),
        "empty note must reconcile goal.list with live-context blocks: {note}"
    );
    assert!(
        note.contains("goal.objective at revision 0")
            && note.contains("goal.objective at revision >= 1")
            && note.contains("Closed goals")
            && note.contains("after their live block retires"),
        "empty note must also scope revision 0 vs >= 1 and closed-goal listing: {note}"
    );

    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn goal_list_still_serves_real_goal_service_records_without_the_empty_note() {
    let fixture = fixture_with_goal("nonempty-goal-list").await;
    let real = fixture.goal_id();
    let fixture = fixture.with_provider(vec![
        tool_call("goal.list", json!({})),
        ScriptedTurn::text("listed"),
    ]);
    fixture
        .run("turn:t2", "submission:list-real", "Keep going.")
        .await;

    let request = fixture.request();
    let result = goal_list_tool_result(&request);
    assert_eq!(result["total"], json!(1), "{result}");
    assert_eq!(result["goals"][0]["goalId"], json!(real), "{result}");
    assert!(
        result.get("note").is_none(),
        "non-empty results carry no empty note: {result}"
    );

    let headers: Vec<&str> = request
        .messages
        .iter()
        .flat_map(|message| message.text.lines())
        .filter(|line| line.contains("[live context] goal.objective"))
        .collect();
    let derived_header = headers
        .iter()
        .find(|line| line.contains("revision 0;"))
        .expect("the turn's earlier derived block was also appended");
    assert!(
        derived_header.contains("derived from the user message at sequence")
            && derived_header.contains("not a Goal-service goal record"),
        "the derived block stays explicitly labelled even beside a recorded goal: {derived_header}"
    );
    let recorded_header = headers
        .iter()
        .find(|line| line.contains("written by event:live-goal"))
        .expect("the recorded Goal-service goal block is present");
    assert!(
        !recorded_header.contains("not a Goal-service goal record")
            && !recorded_header.contains("derived from"),
        "a real Goal-service recorded block is never labelled as a derived non-record: {recorded_header}"
    );
    assert!(
        headers
            .iter()
            .any(|line| line.contains("[live context] goal.objective")
                && line.contains("revision 1;")),
        "the recorded revision 1 block is still rendered: {headers:?}"
    );

    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn recorded_and_derived_live_blocks_and_retired_goal_match_goal_list_contract() {
    let fixture = fixture_with_goal("recorded-derived-coexist").await;
    let real = fixture.goal_id();
    let fixture = fixture.with_provider(vec![
        tool_call(
            "goal.update",
            json!({"goalId": real, "status": "clear", "evidence": "commitment finished"}),
        ),
        tool_call("goal.list", json!({})),
        ScriptedTurn::text("listed after close"),
    ]);
    fixture
        .run("turn:t2", "submission:close-and-list", "Close it and list.")
        .await;

    let request = fixture.request();
    let declared = request
        .tools
        .iter()
        .find(|tool| tool.name == "goal.list")
        .expect("goal.list declared");
    assert_goal_list_description_scope(&declared.description);

    let headers: Vec<&str> = request
        .messages
        .iter()
        .flat_map(|message| message.text.lines())
        .filter(|line| line.contains("goal.objective"))
        .collect();
    assert!(
        headers
            .iter()
            .any(|line| line.contains("[live context] goal.objective")
                && line.contains("revision 0;")),
        "derived revision 0 goal.objective block is present in context: {headers:?}"
    );
    assert!(
        headers
            .iter()
            .any(|line| line.contains("[live context] goal.objective")
                && line.contains("revision 1;")),
        "recorded revision >= 1 goal.objective block is present in context: {headers:?}"
    );
    assert!(
        headers
            .iter()
            .any(|line| line.contains("goal.objective retired; disregard previous versions")),
        "closing the goal retired its recorded live block in context: {headers:?}"
    );

    let result = goal_list_tool_result(&request);
    assert_eq!(
        result["total"],
        json!(1),
        "closed goal still counted by goal.list: {result}"
    );
    assert_eq!(result["count"], json!(1), "{result}");
    let row = result["goals"]
        .as_array()
        .and_then(|rows| rows.iter().find(|row| row["goalId"] == json!(real)))
        .expect("closed goal row still listed");
    assert_eq!(
        row["status"],
        json!("cancelled"),
        "closed goal listed with its closed status: {row}"
    );
    assert!(
        result.get("note").is_none(),
        "non-empty list carries no empty note: {result}"
    );

    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn reading_one_goal_gives_the_model_its_state_and_the_ids_to_retry() {
    let fixture = fixture_with_goal("read").await;
    let real = fixture.goal_id();

    // The same slip `goal.update` was refused for, on the reader: a wrong id must not be a
    // dead end here either, because that is the call the model makes to find the right one.
    let fixture = fixture.with_provider(vec![
        tool_call("goal.read", json!({"goalId": format!("{real}x")})),
        ScriptedTurn::text("wrong id"),
    ]);
    fixture
        .run("turn:t2", "submission:read-typo", "Keep going.")
        .await;
    let seen = fixture.tool_results();
    let refusal = seen
        .lines()
        .find(|line| line.contains("unknown goal"))
        .unwrap_or_else(|| panic!("a mistyped id is refused in words: {seen}"))
        .to_string();
    assert!(
        refusal.contains(&real) && refusal.contains("goal.list"),
        "the reader's refusal names the goal that was meant and how to list ids: {refusal}"
    );

    let fixture = fixture.with_provider(vec![
        tool_call("goal.read", json!({"goalId": real})),
        ScriptedTurn::text("read it"),
    ]);
    fixture
        .run("turn:t3", "submission:read", "Keep going.")
        .await;
    let seen = fixture.tool_results();
    for fact in [
        real.as_str(),
        "\"status\":\"active\"",
        "\"terminal\":false",
        "The user approves the finished report",
        "\"covered\":false",
    ] {
        assert!(
            seen.contains(fact),
            "reading the goal has to carry {fact} — that is what the close/submit choice \
             rests on: {seen}"
        );
    }
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn closing_a_goal_stops_it_and_keeps_the_stated_reason_visible() {
    let fixture = fixture_with_goal("close").await;
    let real = fixture.goal_id();
    let reason = "superseded: the deliverable changed to the dedup-free version";

    let fixture = fixture.with_provider(vec![
        tool_call(
            "goal.update",
            json!({"goalId": real, "status": "clear", "evidence": reason}),
        ),
        ScriptedTurn::text("closed"),
    ]);
    fixture
        .run("turn:t2", "submission:close", "Stop here.")
        .await;

    let (_, closed) = fixture.goal(&real);
    assert_eq!(closed.status, GoalStatus::Cancelled);
    assert_eq!(closed.last_decision, GoalDecision::Cancelled);
    assert!(
        closed.next_action.contains(reason),
        "the reason has to be readable on the goal itself, not only in a private note: {}",
        closed.next_action
    );
    assert_eq!(closed.model_update_note.as_deref(), Some(reason));

    // A closed goal buys no turn: the runner answers with the record instead of calling out.
    let calls = fixture.provider.call_count();
    let settled = fixture
        .harness
        .run_goal(
            &real,
            fixture.harness.instance_identity(),
            CancelToken::new(),
        )
        .await
        .expect("a closed goal is an answer, not an error");
    assert_eq!(settled.status, GoalStatus::Cancelled);
    assert_eq!(
        fixture.provider.call_count(),
        calls,
        "a closed goal must not buy another model request"
    );

    // And a model cannot revive it: only a person resumes a stopped goal.
    let fixture = fixture.with_provider(vec![
        tool_call(
            "goal.update",
            json!({"goalId": real, "status": "active", "evidence": "trying again"}),
        ),
        ScriptedTurn::text("cannot revive"),
    ]);
    fixture
        .run("turn:t3", "submission:revive", "Keep going.")
        .await;
    let seen = fixture.tool_results();
    assert!(
        seen.contains("terminal"),
        "reviving a closed goal has to be refused in words the model can use: {seen}"
    );
    let (_, still_closed) = fixture.goal(&real);
    assert_eq!(still_closed.status, GoalStatus::Cancelled);
    fixture.cleanup();
}
