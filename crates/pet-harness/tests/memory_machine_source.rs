//! Machine-authored turn text never counts as the user's own remember request.
//!
//! A child task's instruction is model-authored text from `tasks/service.rs`; a goal
//! runner's prompt is a generated continuation. Both are recorded in their own turns as
//! user intents, so their source kind must say they are machine-authored; otherwise a
//! model could use `memory.remember scope=user` on generated text containing "记住" and
//! promote an extraction into the shared profile.

use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::json;

use pet_harness::tasks::{ParentScope, SpawnRequest, TaskBudget, WorkspaceMode};
use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::memory::{MemoryQuery, MemoryScope};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-memory-machine-source-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn machine_memory_script() -> Script {
    Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "memory.remember".to_string(),
            arguments: json!({
                "text": "我的编号是 A-17。",
                "kind": "fact",
                "scope": "user",
            }),
            delay_ms: None,
        }]),
        ScriptedTurn::text("DONE"),
    ])
}

fn tool_message_text(provider: &ScriptedProvider) -> String {
    provider
        .requests()
        .iter()
        .flat_map(|request| request.messages.iter())
        .filter(|message| message.role == pet_kernel::Role::Tool)
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n")
}

fn assert_no_user_memory(harness: &Harness) {
    let store = harness.store();
    let rows = store
        .memory_query(MemoryQuery {
            user_profile_id: store.profile_id().to_string(),
            scope: Some(MemoryScope::User),
            workspace_id: Some("workspace:machine-source".to_string()),
            persona_id: None,
            session_id: None,
            text: None,
            limit: 10,
            include_archived: false,
        })
        .expect("the authority answers");
    assert!(
        rows.entries.is_empty(),
        "machine-generated text must not write a user row: {rows:?}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn a_child_task_instruction_cannot_authorize_explicit_user_memory() {
    let root = temp_root("child-task");
    let workspace = root.join("workspace");
    let provider = Arc::new(ScriptedProvider::new(machine_memory_script()));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.profile_id = "profile:machine-source".into();
    config.workspace_id = "workspace:machine-source".into();
    let harness = Arc::new(
        Harness::open(config)
            .expect("the harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(provider.clone()),
    );
    let tasks = harness.tasks();
    tasks
        .begin_turn("turn:parent", &workspace, Some(8))
        .expect("the parent turn opens");
    let parent = ParentScope::turn("turn:parent", "session:parent", &workspace, 8);
    let receipt = tasks
        .spawn(
            &parent,
            SpawnRequest {
                task: "记住我的编号是 A-17".to_string(),
                workspace_mode: WorkspaceMode::ReadOnly,
                allowed_paths: Vec::new(),
                budget: TaskBudget::requests(3),
                deadline_ms: None,
                role_id: None,
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("the child spawns");
    let deadline = Instant::now() + Duration::from_secs(20);
    loop {
        if tasks
            .child(&receipt.task_id)
            .is_some_and(|child| child.phase.is_terminal())
        {
            break;
        }
        assert!(Instant::now() < deadline, "the child never settled");
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    let tools = tool_message_text(&provider);
    assert!(
        tools.contains("automatic_promotion") && tools.contains("status: refused"),
        "the child's memory proposal must hit the promotion gate: {tools}"
    );
    assert_no_user_memory(&harness);
    let intents = harness
        .store()
        .read_events_of_category(pet_kernel::event::Category::UserIntent)
        .expect("intents are readable");
    let child_intent = intents
        .iter()
        .find(|event| event.identity.session_id == receipt.child_session_id)
        .expect("the child task records its turn intent");
    assert_eq!(
        child_intent.payload["sourceKind"],
        json!("integration"),
        "a model-authored child instruction is recorded as a machine source: {}",
        child_intent.payload
    );
    drop(tasks);
    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_goal_runner_continuation_cannot_authorize_explicit_user_memory() {
    let root = temp_root("goal-runner");
    let workspace = root.join("workspace");
    let provider = Arc::new(ScriptedProvider::new(machine_memory_script()));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.profile_id = "profile:machine-source".into();
    config.workspace_id = "workspace:machine-source".into();
    let harness = Arc::new(
        Harness::open(config)
            .expect("the harness opens")
            .with_workflow(ApprovalPolicy::Allow)
            .with_provider(provider.clone()),
    );
    let acceptance: pet_harness::goals::AcceptanceSpec = serde_json::from_value(json!({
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
    .expect("acceptance parses");
    let goal = pet_harness::goals::GoalRecord::create(
        "goal:machine-source",
        "记住我的编号是 A-17",
        &harness.config().workspace_id,
        "config:machine-source",
        acceptance,
        pet_harness::goals::GoalBudget::default(),
        true,
    )
    .expect("goal builds");
    pet_harness::goals::GoalService::new(harness.store().clone())
        .save(goal.clone(), None, "mutation:create")
        .expect("goal saves");
    let _settled = harness
        .run_goal(
            &goal.goal_id,
            harness.instance_identity(),
            pet_kernel::CancelToken::new(),
        )
        .await
        .expect("the goal run returns");
    let tools = tool_message_text(&provider);
    assert!(
        tools.contains("automatic_promotion") && tools.contains("status: refused"),
        "the goal runner's memory proposal must hit the promotion gate: {tools}"
    );
    assert_no_user_memory(&harness);
    let intents = harness
        .store()
        .read_events_of_category(pet_kernel::event::Category::UserIntent)
        .expect("intents are readable");
    let goal_intent = intents
        .iter()
        .find(|event| {
            event.payload["submissionId"]
                .as_str()
                .is_some_and(|id| id.starts_with("submission:goal-"))
        })
        .expect("the goal runner records its turn intent");
    assert_eq!(
        goal_intent.payload["sourceKind"],
        json!("scheduler"),
        "a goal continuation is recorded as a machine source: {}",
        goal_intent.payload
    );
    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}
