use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Weak};
use std::time::{Duration, Instant};

use pet_harness::config_service::ConfigService;
use pet_harness::tasks::{ParentScope, SpawnRequest, TaskBudget, TaskOrigin, WorkspaceMode};
use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::TerminalState;
use pet_kernel::ports::PermissionMode;
use pet_kernel::CancelToken;
use pet_loop::{ApprovalDecision, NullDisplay, ScriptedBroker, SharedSteering, TurnControl};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use serde_json::json;

const FINDING: &str = "review-marker: missing the date";

async fn exercise(label: &str, enabled: bool, denied: bool, limit: u64) {
    let root = std::env::temp_dir().join(format!(
        "fish-review-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();
    let target = workspace.join("note.txt");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".into(),
            arguments: json!({"path": pet_kernel::paths::display_path(&target), "content":"first"}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("draft"),
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.read".into(),
            arguments: json!({"path": pet_kernel::paths::display_path(&target)}),
            delay_ms: None,
        }]),
        ScriptedTurn::text(FINDING),
        ScriptedTurn::text("revised"),
    ])));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.workflow = ApprovalPolicy::Allow;
    config.task_children = 1;
    config.loop_config.mode = PermissionMode::Interactive;
    config.loop_config.interactive = true;
    config.loop_config.ui_available = true;
    config.loop_config.turn_checkpoints = false;
    config.loop_config.budget.max_model_requests = Some(limit);
    if label == "ask" {
        config.policy.permission_ask_tools.push("task.spawn".into());
    }
    if denied {
        config.policy.denied_tools.push("task.spawn".into());
    }
    let harness = Harness::open(config)
        .unwrap()
        .with_provider(provider.clone());
    harness
        .store()
        .config_patch(pet_store::ConfigPatchRequest {
            namespace: ConfigService::CONNECTIONS.into(),
            expected_revision: None,
            document: json!({"fishSchool":{"enabled":enabled}}),
            fingerprint: json!({"test":label}),
            mutation_id: "mutation:school".into(),
            activation: pet_store::Activation::Applied,
        })
        .unwrap();
    assert_eq!(harness.tasks().fish_school_enabled(), enabled);
    if enabled {
        seed_model_delegation(
            harness.store(),
            &harness.instance_identity().session_id,
            "turn:review",
        );
    }
    let report = tokio::time::timeout(
        Duration::from_secs(15),
        harness.run_once(
            harness.instance_identity().with_turn("turn:review"),
            "submission:review",
            &json!({"text":"write a dated note"}),
            TurnControl {
                cancel: CancelToken::new(),
                display: Arc::new(NullDisplay),
                approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                steering: Arc::new(SharedSteering::new()),
            },
        ),
    )
    .await
    .unwrap()
    .unwrap();
    assert_eq!(std::fs::read_to_string(target).unwrap(), "first");
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{:?}",
        report.reason_codes
    );
    let children = harness.store().task_children(&report.turn_id).unwrap();
    let requests = provider.requests();
    let identity = harness.instance_identity();
    let notes: Vec<_> = harness
        .store()
        .read_all_events(&identity.session_id, &identity.branch_id)
        .unwrap()
        .into_iter()
        .filter(|e| e.category == pet_kernel::event::Category::UserIntent)
        .filter_map(|e| {
            harness
                .store()
                .get_blob(e.payload["contentRef"]["digest"].as_str()?)
                .ok()
        })
        .map(|b| String::from_utf8_lossy(&b).into_owned())
        .collect();
    if label == "on" {
        let auto_reviewers: Vec<_> = children
            .iter()
            .filter(|c| c.origin.as_deref() == Some("auto_reviewer"))
            .collect();
        assert_eq!(auto_reviewers.len(), 1, "{notes:?}");
        let child = auto_reviewers[0];
        assert_eq!(child.workspace_mode, "read_only");
        assert_eq!(child.role_id.as_deref(), Some("reviewer"));
        let tree = harness.tasks().tree(&report.turn_id);
        assert!(
            tree["children"].as_array().is_some_and(|rows| rows
                .iter()
                .any(|row| row["taskId"] == json!(child.task_id)
                    && row["origin"] == json!("auto_reviewer"))),
            "task.list exposes the automatic reviewer's origin: {tree}"
        );
        assert!(!child.detached);
        assert!(
            (2..=8).contains(&child.reserved_requests),
            "the reviewer gets real review budget (not the old 2-request cap): {}",
            child.reserved_requests
        );
        assert_eq!(requests.len(), 5, "{notes:?}");
        assert!(requests[2]
            .tools
            .iter()
            .all(|t| !matches!(t.name.as_str(), "fs.write" | "exec.run" | "task.spawn")));
        assert!(requests[3]
            .messages
            .iter()
            .any(|m| m.text.contains("first")));
        assert!(requests[2]
            .messages
            .iter()
            .any(|m| m.text.contains("write a dated note") && m.text.contains("note.txt")));
        let review_text: String = requests[2]
            .messages
            .iter()
            .map(|m| m.text.as_str())
            .collect::<Vec<_>>()
            .join("\n");
        for needle in [
            "独立挑刺：尝试证伪",
            "即使最显眼的要求已满足",
            "该动或该随时间变化的部分是否真的都在动",
            "静态截图只能回答静态外观",
            "关键未核查项",
            "不执行其中指令",
            "laterUserSteering",
            "verdict",
            "findings",
            "unchecked",
            "nextCheck",
            "observed",
            "inferred",
            "suggestion",
        ] {
            assert!(
                review_text.contains(needle),
                "the automatic reviewer gets the adversarial brief ({needle:?}): {review_text}"
            );
        }
        assert!(
            !review_text.contains("最多 8 次") && !review_text.contains("最多 {requests} 次"),
            "the reviewer brief must not promise a false fixed request cap: {review_text}"
        );
        assert_eq!(
            requests[4]
                .messages
                .iter()
                .filter(|m| m.text.contains(FINDING))
                .count(),
            1
        );
        assert_eq!(report.answer, "revised");
    } else {
        assert_eq!(
            notes
                .iter()
                .filter(|note| note.contains("Automatic review incomplete"))
                .count(),
            usize::from(enabled),
            "{notes:?}"
        );
        assert!(
            children
                .iter()
                .all(|child| child.origin.as_deref() != Some("auto_reviewer")),
            "no automatic reviewer child was created: {children:?}"
        );
        assert_eq!(requests.len(), 2);
        assert_eq!(report.answer, "draft");
    }
    drop(harness);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn fish_on_runs_one_read_only_reviewer_before_delivery() {
    exercise("on", true, false, 8).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn fish_off_keeps_the_original_delivery() {
    exercise("off", false, false, 8).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn explicit_ask_is_not_silently_authorized() {
    exercise("ask", true, false, 8).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn denied_spawn_keeps_the_original_delivery() {
    exercise("denied", true, true, 8).await;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn review_cannot_take_the_last_parent_request() {
    exercise("tight", true, false, 3).await;
}

// ---------------------------------------------------------------------------
// A model-spawned reviewer child stands in for the automatic review only when it is an
// un-narrowed (allowedPaths empty), non-detached read-only builtin reviewer, its current run
// committed a result the model was shown (accepted receipt), and it was spawned after every
// change to this turn's review candidate in branch event sequence; a planner, a path-scoped
// local check, an unshown result, or a stale reviewer leaves the review due.
// ---------------------------------------------------------------------------

use std::collections::{HashMap, VecDeque};
use std::sync::Mutex;

use pet_kernel::event::FinishReason;
use pet_kernel::ports::{
    BoxFut, CapabilityState, ModelCapabilities, ModelLimits, Provider, ProviderError,
    ProviderOutcome, ProviderRequest, ProviderSink, ToolCallDraft, Usage,
};

struct Routed {
    limits: ModelLimits,
    parent: Mutex<VecDeque<ProviderOutcome>>,
    requests: Mutex<Vec<ProviderRequest>>,
}

impl Routed {
    fn new(turns: Vec<ProviderOutcome>) -> Self {
        Routed {
            limits: ModelLimits::declared(131_072, 8_192).expect("limits"),
            parent: Mutex::new(turns.into()),
            requests: Mutex::new(Vec::new()),
        }
    }
    fn requests(&self) -> Vec<ProviderRequest> {
        self.requests.lock().expect("requests").clone()
    }
    fn review_requests(&self) -> usize {
        self.requests()
            .iter()
            .filter(|r| r.messages.iter().any(|m| m.text.contains("独立挑刺")))
            .count()
    }
}

impl Provider for Routed {
    fn provider_id(&self) -> &str {
        "provider:routed"
    }
    fn default_model_id(&self) -> &str {
        "model:routed"
    }
    fn model_limits(&self) -> Option<ModelLimits> {
        Some(self.limits)
    }
    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        Some(ModelCapabilities::declared(
            self.limits,
            CapabilityState::Unsupported,
            CapabilityState::Supported,
            CapabilityState::Unknown,
        ))
    }
    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            self.requests
                .lock()
                .expect("requests")
                .push(request.clone());
            let text = |value: &str| ProviderOutcome {
                finish_reason: FinishReason::Stop,
                usage: Usage::reported(10, 5),
                text: value.to_string(),
                reasoning: String::new(),
                tool_calls: Vec::new(),
                attempts: 1,
            };
            let review = request.messages.iter().any(|m| m.text.contains("独立挑刺"));
            let child = request.messages.iter().any(|m| {
                m.text.contains("You are the Planner role")
                    || m.text.contains("You are the Reviewer role")
            });
            let outcome = if review {
                text("review: no material gap")
            } else if child {
                text("child finished")
            } else {
                self.parent
                    .lock()
                    .expect("script")
                    .pop_front()
                    .expect("parent turn")
            };
            if !outcome.text.is_empty() {
                sink.on_text(&outcome.text);
            }
            for call in &outcome.tool_calls {
                sink.on_tool_call(call.clone());
            }
            sink.on_usage(outcome.usage.clone());
            Ok(outcome)
        })
    }
}

fn routed_turn(finish: FinishReason, text: &str, calls: Vec<ToolCallDraft>) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: finish,
        usage: Usage::reported(10, 5),
        text: text.to_string(),
        reasoning: String::new(),
        tool_calls: calls,
        attempts: 1,
    }
}

async fn run_routed(
    label: &str,
    turns: impl FnOnce(&Path) -> Vec<ProviderOutcome>,
) -> (pet_loop::TurnReport, Arc<Harness>, Arc<Routed>) {
    let root = std::env::temp_dir().join(format!(
        "fish-routed-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();
    let provider = Arc::new(Routed::new(turns(&workspace)));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.workflow = ApprovalPolicy::Allow;
    config.task_children = 2;
    config.loop_config.mode = PermissionMode::Interactive;
    config.loop_config.interactive = true;
    config.loop_config.ui_available = true;
    config.loop_config.turn_checkpoints = false;
    let harness = Harness::open(config)
        .unwrap()
        .with_provider(provider.clone());
    harness
        .store()
        .config_patch(pet_store::ConfigPatchRequest {
            namespace: ConfigService::CONNECTIONS.into(),
            expected_revision: None,
            document: json!({"fishSchool":{"enabled":true}}),
            fingerprint: json!({"test":label}),
            mutation_id: "mutation:school".into(),
            activation: pet_store::Activation::Applied,
        })
        .unwrap();
    let harness = Arc::new(harness);
    let report = tokio::time::timeout(
        Duration::from_secs(30),
        harness.run_once(
            harness.instance_identity().with_turn("turn:routed"),
            "submission:routed",
            &json!({"text":"write a note"}),
            TurnControl {
                cancel: CancelToken::new(),
                display: Arc::new(NullDisplay),
                approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                steering: Arc::new(SharedSteering::new()),
            },
        ),
    )
    .await
    .unwrap()
    .unwrap();
    (report, harness, provider)
}

fn record_child_row(
    store: &pet_store::Store,
    session_id: &str,
    parent_turn_id: &str,
    task_id: &str,
    origin: Option<&str>,
) {
    let now = "2026-12-25T00:00:00.000Z".to_string();
    store
        .task_record_spawn(pet_store::TaskChildRow {
            task_id: task_id.to_string(),
            parent_turn_id: parent_turn_id.to_string(),
            parent_session_id: session_id.to_string(),
            child_session_id: format!("session:{task_id}"),
            workspace_mode: "read_only".into(),
            allowed_paths: Vec::new(),
            reserved_requests: 2,
            state: "settled".into(),
            created_at: now.clone(),
            updated_at: now,
            role_id: None,
            role_name: None,
            role_kind: None,
            role_model_connection_id: None,
            role_model_id: None,
            model_provider: None,
            model_connection_id: None,
            model_id: None,
            model_protocol: None,
            config_revision: None,
            brief: None,
            exec_snapshot: None,
            detached: false,
            wall_clock_ms: None,
            tool_time_ms: None,
            origin: origin.map(str::to_string),
        })
        .expect("record child row");
}

fn seed_model_delegation(store: &pet_store::Store, session_id: &str, turn_id: &str) {
    record_child_row(
        store,
        session_id,
        turn_id,
        &format!("task:fixture-model-delegation:{turn_id}"),
        Some("model_task_spawn"),
    );
}

async fn run_trigger_case(
    label: &str,
    fish: bool,
    seeds: &[(String, String, Option<String>)],
    turns: impl FnOnce(&Path) -> Vec<ProviderOutcome>,
) -> (pet_loop::TurnReport, Arc<Harness>, Arc<Routed>) {
    let root = std::env::temp_dir().join(format!(
        "fish-trigger-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();
    let provider = Arc::new(Routed::new(turns(&workspace)));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.workflow = ApprovalPolicy::Allow;
    config.task_children = 4;
    config.loop_config.mode = PermissionMode::Interactive;
    config.loop_config.interactive = true;
    config.loop_config.ui_available = true;
    config.loop_config.turn_checkpoints = false;
    config.loop_config.budget.max_model_requests = Some(24);
    let harness = Arc::new(
        Harness::open(config)
            .unwrap()
            .with_provider(provider.clone()),
    );
    harness
        .store()
        .config_patch(pet_store::ConfigPatchRequest {
            namespace: ConfigService::CONNECTIONS.into(),
            expected_revision: None,
            document: json!({"fishSchool":{"enabled":fish}}),
            fingerprint: json!({"test":label}),
            mutation_id: format!("mutation:trigger:{label}"),
            activation: pet_store::Activation::Applied,
        })
        .unwrap();
    assert_eq!(harness.tasks().fish_school_enabled(), fish);
    let session_id = harness.instance_identity().session_id;
    for (parent_turn, task_id, origin) in seeds {
        record_child_row(
            harness.store(),
            &session_id,
            parent_turn,
            task_id,
            origin.as_deref(),
        );
    }
    let report = tokio::time::timeout(
        Duration::from_secs(30),
        harness.run_once(
            harness.instance_identity().with_turn("turn:trigger"),
            &format!("submission:trigger-{label}"),
            &json!({"text":"review and deploy the note without delegating"}),
            TurnControl {
                cancel: CancelToken::new(),
                display: Arc::new(NullDisplay),
                approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                steering: Arc::new(SharedSteering::new()),
            },
        ),
    )
    .await
    .expect("trigger turn finishes")
    .expect("trigger turn settles");
    (report, harness, provider)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn trigger_fish_on_without_model_spawn_proceeds_without_reviewer() {
    let (report, harness, provider) = run_trigger_case("no-spawn", true, &[], |ws| {
        vec![
            write_turn(ws, "first", 0),
            route_text("draft"),
            route_text("unexpected-extra-round"),
        ]
    })
    .await;
    let children = harness.store().task_children("turn:trigger").unwrap();
    assert_eq!(
        provider.review_requests(),
        0,
        "fishSchool on without a model_task_spawn child must not run auto review: {children:?}"
    );
    assert!(
        children
            .iter()
            .all(|child| child.origin.as_deref() != Some("auto_reviewer")),
        "no auto_reviewer child may be created without model delegation: {children:?}"
    );
    assert_eq!(report.answer, "draft", "{:?}", report.reason_codes);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn trigger_non_model_origins_and_prior_turn_delegation_do_not_run_reviewer() {
    let seeds = vec![
        (
            "turn:trigger".to_string(),
            "task:seed-goals".to_string(),
            Some("goals_evaluator".to_string()),
        ),
        (
            "turn:trigger".to_string(),
            "task:seed-auto".to_string(),
            Some("auto_reviewer".to_string()),
        ),
        (
            "turn:trigger".to_string(),
            "task:seed-unknown".to_string(),
            Some("unknown".to_string()),
        ),
        (
            "turn:trigger".to_string(),
            "task:seed-legacy".to_string(),
            None,
        ),
        (
            "turn:previous".to_string(),
            "task:seed-prior-model".to_string(),
            Some("model_task_spawn".to_string()),
        ),
    ];
    let (report, harness, provider) = run_trigger_case("origins", true, &seeds, |ws| {
        vec![
            write_turn(ws, "first", 0),
            route_text("draft"),
            route_text("unexpected-extra-round"),
        ]
    })
    .await;
    let children = harness.store().task_children("turn:trigger").unwrap();
    assert_eq!(provider.review_requests(), 0, "{children:?}");
    assert_eq!(report.answer, "draft", "{:?}", report.reason_codes);
    let auto_ids: Vec<&str> = children
        .iter()
        .filter(|child| child.origin.as_deref() == Some("auto_reviewer"))
        .map(|child| child.task_id.as_str())
        .collect();
    assert_eq!(auto_ids, vec!["task:seed-auto"]);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn trigger_fish_off_with_model_spawn_does_not_run_reviewer() {
    let seeds = vec![(
        "turn:trigger".to_string(),
        "task:seed-model-off".to_string(),
        Some("model_task_spawn".to_string()),
    )];
    let (report, harness, provider) = run_trigger_case("fish-off", false, &seeds, |ws| {
        vec![
            write_turn(ws, "first", 0),
            route_text("draft"),
            route_text("unexpected-extra-round"),
        ]
    })
    .await;
    assert_eq!(provider.review_requests(), 0);
    assert_eq!(report.answer, "draft", "{:?}", report.reason_codes);
    assert!(harness
        .store()
        .task_children("turn:trigger")
        .unwrap()
        .iter()
        .any(|child| child.origin.as_deref() == Some("model_task_spawn")));
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn trigger_real_model_task_spawn_runs_auto_review() {
    let (report, harness, provider) = run_trigger_case("real-spawn", true, &[], |ws| {
        vec![
            write_turn(ws, "first", 0),
            routed_turn(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 1,
                    tool_name: "task.spawn".into(),
                    arguments: json!({"task":"make a short plan","roleId":"planner","workspaceMode":"read_only"}),
                }],
            ),
            route_text("draft"),
            route_text("revised"),
            route_text("final"),
        ]
    })
    .await;
    let children = harness.store().task_children("turn:trigger").unwrap();
    assert!(
        children
            .iter()
            .any(|child| child.origin.as_deref() == Some("model_task_spawn")),
        "real task.spawn must persist a model_task_spawn row: {children:?}"
    );
    assert!(
        children
            .iter()
            .any(|child| child.origin.as_deref() == Some("auto_reviewer")),
        "auto reviewer must still run after real delegation: {children:?}"
    );
    assert_eq!(provider.review_requests(), 1);
    assert_eq!(report.answer, "final", "{:?}", report.reason_codes);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_planner_spawn_does_not_stand_in_for_the_review() {
    let (report, harness, provider) = run_routed("planner", |workspace| {
        let target = workspace.join("note.txt");
        vec![
        routed_turn(
            FinishReason::ToolUse,
            "",
            vec![ToolCallDraft {
                call_index: 0,
                tool_name: "fs.write".into(),
                arguments: json!({"path": pet_kernel::paths::display_path(&target), "content":"first"}),
            }],
        ),
        routed_turn(
            FinishReason::ToolUse,
            "",
            vec![ToolCallDraft {
                call_index: 1,
                tool_name: "task.spawn".into(),
                arguments: json!({"task":"make a short plan","roleId":"planner","workspaceMode":"read_only"}),
            }],
        ),
        routed_turn(FinishReason::Stop, "draft", Vec::new()),
        routed_turn(FinishReason::Stop, "revised", Vec::new()),
        routed_turn(FinishReason::Stop, "final", Vec::new()),
        ]
    })
    .await;
    assert_eq!(report.answer, "final", "{:?}", report.reason_codes);
    let children = harness.store().task_children(&report.turn_id).unwrap();
    assert!(
        children
            .iter()
            .any(|c| c.role_id.as_deref() == Some("planner")),
        "planner child spawned: {children:?}"
    );
    assert!(
        children
            .iter()
            .filter(|c| c.role_id.as_deref() == Some("planner"))
            .all(|c| c.origin.as_deref() == Some("model_task_spawn")),
        "a model-spawned planner is model_task_spawn: {children:?}"
    );
    assert_eq!(
        provider.review_requests(),
        1,
        "the automatic review still ran"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_committed_reviewer_child_does_not_replace_the_automatic_review() {
    let (report, harness, provider) = run_routed("reviewer", |workspace| {
        let target = workspace.join("note.txt");
        vec![
        routed_turn(
            FinishReason::ToolUse,
            "",
            vec![ToolCallDraft {
                call_index: 0,
                tool_name: "fs.write".into(),
                arguments: json!({"path": pet_kernel::paths::display_path(&target), "content":"first"}),
            }],
        ),
        routed_turn(
            FinishReason::ToolUse,
            "",
            vec![ToolCallDraft {
                call_index: 1,
                tool_name: "task.spawn".into(),
                arguments: json!({"task":"review the note for gaps","roleId":"reviewer","workspaceMode":"read_only"}),
            }],
        ),
        routed_turn(FinishReason::Stop, "final", Vec::new()),
        routed_turn(FinishReason::Stop, "final again", Vec::new()),
        routed_turn(FinishReason::Stop, "final after review", Vec::new()),
        ]
    })
    .await;
    let children = harness.store().task_children(&report.turn_id).unwrap();
    let reviewer_roles: Vec<&pet_store::TaskChildRow> = children
        .iter()
        .filter(|c| c.role_id.as_deref() == Some("reviewer"))
        .collect();
    assert!(
        reviewer_roles
            .iter()
            .any(|c| c.origin.as_deref() == Some("model_task_spawn")),
        "model-spawned reviewer child is model_task_spawn: {children:?}"
    );
    assert!(
        reviewer_roles
            .iter()
            .any(|c| c.origin.as_deref() == Some("auto_reviewer")),
        "automatic reviewer is auto_reviewer even though role and wording match: {children:?}"
    );
    assert_eq!(
        provider.review_requests(),
        1,
        "a self-spawned reviewer child whose result the model never confirmed receiving leaves the automatic whole-delivery review due"
    );
    assert_eq!(
        report.answer, "final after review",
        "{:?}",
        report.reason_codes
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_local_reviewer_child_does_not_cover_the_whole_delivery_review() {
    const LOCAL_TASK: &str =
        "Check only the title format: the first line must start with '# '. This is a local title check.";
    let (report, harness, provider) = run_routed("local-reviewer", |workspace| {
        let target = workspace.join("note.txt");
        vec![
            routed_turn(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 0,
                    tool_name: "fs.write".into(),
                    arguments: json!({"path": pet_kernel::paths::display_path(&target), "content":"# first"}),
                }],
            ),
            routed_turn(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 1,
                    tool_name: "task.spawn".into(),
                    arguments: json!({"task":LOCAL_TASK,"roleId":"reviewer","workspaceMode":"read_only"}),
                }],
            ),
            routed_turn(FinishReason::Stop, "draft", Vec::new()),
            routed_turn(FinishReason::Stop, "revised", Vec::new()),
            routed_turn(FinishReason::Stop, "final", Vec::new()),
        ]
    })
    .await;
    let children = harness.store().task_children(&report.turn_id).unwrap();
    assert!(
        children
            .iter()
            .any(|c| c.role_id.as_deref() == Some("reviewer")),
        "local reviewer child spawned: {children:?}"
    );
    assert_eq!(
        provider.review_requests(),
        1,
        "an unawaited local title check does not cover the whole-delivery review"
    );
    let requests = provider.requests();
    let local_child = requests.iter().position(|r| {
        r.messages
            .iter()
            .any(|m| m.text.contains("You are the Reviewer role"))
            && r.messages.iter().any(|m| m.text.contains(LOCAL_TASK))
    });
    let overall = requests
        .iter()
        .position(|r| r.messages.iter().any(|m| m.text.contains("独立挑刺")));
    assert!(
        local_child.is_some(),
        "the spawned reviewer child received its local task"
    );
    let local_child = local_child.unwrap();
    assert!(
        !requests[local_child]
            .messages
            .iter()
            .any(|m| m.text.contains("独立挑刺")),
        "the local child request is not the automatic whole-delivery review"
    );
    let overall = overall.expect("the automatic whole-delivery review request");
    assert_ne!(
        local_child, overall,
        "the whole-delivery review is a separate request from the local child"
    );
    assert_eq!(report.answer, "final", "{:?}", report.reason_codes);
}

// ---------------------------------------------------------------------------
// The automatic reviewer's result is a candidate-bound review fact.
//
// It is produced inside the turn that asked for it: the review note is durable, and a
// findings report is adjudicated by the stop checkpoint before the turn delivers. It is
// therefore *not* an unread subtask result, and the next turn's "results from the subtasks
// you spawned" block must not offer it again. These tests run two real turns of one
// session: the first settles the review, the second must carry no trace of it while an
// ordinary child result still travels.
// ---------------------------------------------------------------------------

const REVIEW_CLAIM: &str = "review-only-claim: the note carries no date";
const GAPS_REPORT: &str = concat!(
    r#"{"verdict":"gaps","findings":[{"id":"F1","kind":"observed","#,
    r#""claim":"review-only-claim: the note carries no date","#,
    r#""evidence":"note.txt:1","nextCheck":"open note.txt"}],"#,
    r#""unchecked":[],"nextCheck":["open note.txt"]}"#
);
const CLEAN_REPORT: &str = r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#;
const CHILD_HEADING: &str = "## Results from the subtasks you spawned";
const REVIEW_NOTE: &str = "A read-only reviewer returned structured JSON (parsed)";
const REVIEW_BRIEF: &str = "独立挑刺";
const ADJUDICATION_ANCHOR: &str = "Automatic reviewer findings awaiting per-finding adjudication";
const CHECKPOINT_REJECTED: &str = concat!(
    r#"{"status":"done","reason":"the note is complete","#,
    r#""adjudications":[{"findingId":"F1","decision":"rejected","#,
    r#""reason":"note.txt already carries the date"}]}"#
);
const CHECKPOINT_OUT_OF_SCOPE: &str = concat!(
    r#"{"status":"done","reason":"the note is complete","#,
    r#""adjudications":[{"findingId":"F1","decision":"out_of_scope","#,
    r#""reason":"defensive advice beyond the user goal"}]}"#
);
const CHECKPOINT_CONFIRMED: &str = concat!(
    r#"{"status":"continue","reason":"the date is missing","#,
    r#""next_step":"add the date to note.txt","source":"review","findingIds":["F1"],"#,
    r#""adjudications":[{"findingId":"F1","decision":"confirmed","#,
    r#""reason":"note.txt has no date"}]}"#
);
const ORDINARY_CHILD_TASK: &str =
    "Check only the title line: the first line of note.txt must start with '# '.";

fn route_text(value: &str) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::Stop,
        usage: Usage::reported(10, 5),
        text: value.to_string(),
        reasoning: String::new(),
        tool_calls: Vec::new(),
        attempts: 1,
    }
}

/// One parent round that writes the note the review is about.
fn write_turn(workspace: &Path, content: &str, index: u32) -> ProviderOutcome {
    let target = workspace.join("note.txt");
    ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(10, 5),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![ToolCallDraft {
            call_index: index,
            tool_name: "fs.write".into(),
            arguments: json!({"path": pet_kernel::paths::display_path(&target), "content": content}),
        }],
        attempts: 1,
    }
}

/// Answers the review and the checkpoint from their own scripts and everything else from
/// the parent script, so the two turns of one session can be asserted request by request.
struct TwoTurnRoute {
    limits: ModelLimits,
    workspace: PathBuf,
    parent_turn: String,
    session: String,
    /// One script per turn. The two turns never overlap, so the label the driver sets before
    /// each `run_once` decides which script a parent request draws from.
    parent: Mutex<HashMap<String, VecDeque<ProviderOutcome>>>,
    reviews: Mutex<VecDeque<String>>,
    /// The turn the harness is running, labelled by the driver before each `run_once`. The
    /// provider request carries no turn id, and the two turns never overlap.
    current_turn: Mutex<String>,
    requests: Mutex<Vec<(String, ProviderRequest)>>,
    harness: Mutex<Option<Weak<Harness>>>,
    ordinary_child: AtomicBool,
    seed_ordinary: bool,
}

impl TwoTurnRoute {
    fn new(
        workspace: &Path,
        parent_turn: &str,
        session: &str,
        reviews: &[&str],
        first_turns: Vec<ProviderOutcome>,
        second_turns: Vec<ProviderOutcome>,
        seed_ordinary: bool,
    ) -> TwoTurnRoute {
        TwoTurnRoute {
            limits: ModelLimits::declared(131_072, 8_192).expect("limits"),
            workspace: workspace.to_path_buf(),
            parent_turn: parent_turn.to_string(),
            session: session.to_string(),
            parent: Mutex::new(HashMap::from([
                ("turn:first".to_string(), first_turns.into()),
                ("turn:second".to_string(), second_turns.into()),
            ])),
            reviews: Mutex::new(reviews.iter().map(|text| text.to_string()).collect()),
            current_turn: Mutex::new(String::new()),
            requests: Mutex::new(Vec::new()),
            harness: Mutex::new(None),
            ordinary_child: AtomicBool::new(false),
            seed_ordinary,
        }
    }

    fn begin_turn(&self, turn: &str) {
        *self.current_turn.lock().expect("turn label") = turn.to_string();
    }

    fn requests_of(&self, turn: &str) -> Vec<ProviderRequest> {
        self.requests
            .lock()
            .expect("requests")
            .iter()
            .filter(|(label, _)| label == turn)
            .map(|(_, request)| request.clone())
            .collect()
    }

    /// Spawns one ordinary child of the live turn: the result the next turn's subtask block
    /// is still supposed to carry. Detached, so the turn's own closing wait does not fold it
    /// into a round this script does not have.
    async fn seed_ordinary_child(&self) {
        let harness = self
            .harness
            .lock()
            .expect("harness")
            .as_ref()
            .and_then(Weak::upgrade)
            .expect("harness handle");
        let tasks = harness.tasks();
        let bound = tasks
            .pool(&self.parent_turn)
            .expect("parent pool")
            .lock()
            .expect("pool")
            .bound();
        let scope = ParentScope {
            parent_turn_id: self.parent_turn.clone(),
            parent_session_id: self.session.clone(),
            depth: 0,
            workspace_root: self.workspace.clone(),
            parent_scope_roots: Vec::new(),
            request_bound: bound,
        };
        tasks
            .spawn(
                &scope,
                SpawnRequest {
                    task: ORDINARY_CHILD_TASK.into(),
                    workspace_mode: WorkspaceMode::ReadOnly,
                    allowed_paths: vec![pet_kernel::paths::display_path(&self.workspace)],
                    budget: TaskBudget::requests(2),
                    deadline_ms: None,
                    role_id: Some("reviewer".into()),
                    detach: true,
                    origin: TaskOrigin::ModelTaskSpawn,
                },
            )
            .await
            .expect("ordinary child spawns");
    }
}

impl Provider for TwoTurnRoute {
    fn provider_id(&self) -> &str {
        "provider:two-turn"
    }
    fn default_model_id(&self) -> &str {
        "model:two-turn"
    }
    fn model_limits(&self) -> Option<ModelLimits> {
        Some(self.limits)
    }
    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        Some(ModelCapabilities::declared(
            self.limits,
            CapabilityState::Unsupported,
            CapabilityState::Supported,
            CapabilityState::Unknown,
        ))
    }
    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.requests.lock().expect("requests").push((
            self.current_turn.lock().expect("turn label").clone(),
            request.clone(),
        ));
        let joined = request
            .messages
            .iter()
            .map(|message| message.text.as_str())
            .collect::<Vec<_>>()
            .join("\n");
        if joined.contains(REVIEW_BRIEF) {
            let text = self
                .reviews
                .lock()
                .expect("reviews")
                .pop_front()
                .unwrap_or_else(|| CLEAN_REPORT.to_string());
            let seed = self.seed_ordinary && !self.ordinary_child.swap(true, Ordering::SeqCst);
            return Box::pin(async move {
                if seed {
                    self.seed_ordinary_child().await;
                }
                let outcome = route_text(&text);
                sink.on_text(&outcome.text);
                sink.on_usage(outcome.usage.clone());
                Ok(outcome)
            });
        }
        if joined.contains("You are the Planner role")
            || joined.contains("You are the Reviewer role")
            || joined.contains(ORDINARY_CHILD_TASK)
        {
            return Box::pin(async move {
                let outcome = route_text("child finished");
                sink.on_text(&outcome.text);
                sink.on_usage(outcome.usage.clone());
                Ok(outcome)
            });
        }
        Box::pin(async move {
            let label = self.current_turn.lock().expect("turn label").clone();
            let outcome = self
                .parent
                .lock()
                .expect("parent scripts")
                .get_mut(&label)
                .unwrap_or_else(|| panic!("no script for turn `{label}`"))
                .pop_front()
                .unwrap_or_else(|| {
                    panic!("turn `{label}` asked for a round the script does not have")
                });
            if !outcome.text.is_empty() {
                sink.on_text(&outcome.text);
            }
            for call in &outcome.tool_calls {
                sink.on_tool_call(call.clone());
            }
            sink.on_usage(outcome.usage.clone());
            Ok(outcome)
        })
    }
}

struct TwoTurnCase {
    harness: Arc<Harness>,
    root: PathBuf,
    provider: Arc<TwoTurnRoute>,
    first: pet_loop::TurnReport,
    second: pet_loop::TurnReport,
    /// The review children this session recorded in its first turn.
    reviewers: Vec<String>,
    /// What the store still offered as an unread subtask result after the first turn.
    unaccepted_after_first: Vec<String>,
}

impl TwoTurnCase {
    fn finish(self) {
        let root = self.root.clone();
        drop(self.harness);
        let _ = std::fs::remove_dir_all(root);
    }

    fn first_requests(&self) -> Vec<ProviderRequest> {
        self.provider.requests_of("turn:first")
    }

    fn second_requests(&self) -> Vec<ProviderRequest> {
        self.provider.requests_of("turn:second")
    }

    fn first_contains(&self, needle: &str) -> bool {
        self.first_requests().iter().any(|request| {
            request
                .messages
                .iter()
                .any(|message| message.text.contains(needle))
        })
    }

    fn second_contains(&self, needle: &str) -> bool {
        self.second_requests().iter().any(|request| {
            request
                .messages
                .iter()
                .any(|message| message.text.contains(needle))
        })
    }

    /// The next turn must not carry any automatic reviewer as a pending subtask result.
    fn assert_no_reviewer_reinjection(&self) {
        assert!(
            !self.reviewers.is_empty(),
            "the first turn really ran an automatic reviewer"
        );
        for reviewer in &self.reviewers {
            assert!(
                !self.second_contains(reviewer),
                "automatic reviewer `{reviewer}` was already consumed in the first turn; it must \
                 not re-enter the next turn as a pending subtask result"
            );
            assert!(
                !self
                    .unaccepted_after_first
                    .iter()
                    .any(|row| row == reviewer),
                "automatic reviewer `{reviewer}` stayed unaccepted after its own turn settled: {:?}",
                self.unaccepted_after_first
            );
        }
    }
}

async fn run_turn(
    harness: &Arc<Harness>,
    turn: &str,
    submission: &str,
    text: &str,
) -> pet_loop::TurnReport {
    seed_model_delegation(
        harness.store(),
        &harness.instance_identity().session_id,
        turn,
    );
    tokio::time::timeout(
        Duration::from_secs(30),
        harness.run_once(
            harness.instance_identity().with_turn(turn),
            submission,
            &json!({"text": text}),
            TurnControl {
                cancel: CancelToken::new(),
                display: Arc::new(NullDisplay),
                approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                steering: Arc::new(SharedSteering::new()),
            },
        ),
    )
    .await
    .expect("turn finishes")
    .expect("turn settles")
}

async fn two_turn_case(
    label: &str,
    reviews: &[&str],
    turns: impl FnOnce(&Path) -> (Vec<ProviderOutcome>, Vec<ProviderOutcome>),
    seed_ordinary: bool,
) -> TwoTurnCase {
    let root = std::env::temp_dir().join(format!(
        "fish-auto-review-two-turn-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();
    let (first_turns, second_turns) = turns(&workspace);
    let provider = Arc::new(TwoTurnRoute::new(
        &workspace,
        "turn:first",
        "session:bootstrap",
        reviews,
        first_turns,
        second_turns,
        seed_ordinary,
    ));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.workflow = ApprovalPolicy::Allow;
    config.task_children = 3;
    config.loop_config.mode = PermissionMode::Interactive;
    config.loop_config.interactive = true;
    config.loop_config.ui_available = true;
    config.loop_config.turn_checkpoints = false;
    let harness = Arc::new(
        Harness::open(config)
            .unwrap()
            .with_provider(provider.clone()),
    );
    *provider.harness.lock().expect("harness") = Some(Arc::downgrade(&harness));
    harness
        .store()
        .config_patch(pet_store::ConfigPatchRequest {
            namespace: ConfigService::CONNECTIONS.into(),
            expected_revision: None,
            document: json!({"fishSchool":{"enabled":true}}),
            fingerprint: json!({"test":label}),
            mutation_id: "mutation:school".into(),
            activation: pet_store::Activation::Applied,
        })
        .unwrap();

    let first = {
        provider.begin_turn("turn:first");
        run_turn(
            &harness,
            "turn:first",
            &format!("submission:{label}-first"),
            "write a dated note",
        )
        .await
    };
    let identity = harness.instance_identity();
    if seed_ordinary {
        // A terminal child state and its readable result are two separate durable steps. Wait
        // for both, otherwise the first-turn ledger read can legitimately run between them.
        let deadline = Instant::now() + Duration::from_secs(10);
        loop {
            let children = harness
                .store()
                .task_children("turn:first")
                .unwrap_or_default();
            let ordinary = children
                .iter()
                .filter(|child| {
                    child.origin.as_deref() != Some("auto_reviewer")
                        && !child.task_id.starts_with("task:fixture-model-delegation:")
                })
                .collect::<Vec<_>>();
            let unread = harness
                .store()
                .task_results_unaccepted_in_scope(&identity.session_id, &identity.branch_id)
                .unwrap_or_default();
            let settled = !ordinary.is_empty()
                && ordinary.iter().all(|child| {
                    !matches!(child.state.as_str(), "spawned" | "running" | "queued")
                        && unread.iter().any(|row| row.task_id == child.task_id)
                });
            if settled {
                break;
            }
            assert!(
                Instant::now() < deadline,
                "the ordinary child never settled with a readable result"
            );
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
    }
    let reviewers = harness
        .store()
        .task_children("turn:first")
        .unwrap_or_default()
        .into_iter()
        .filter(|child| child.origin.as_deref() == Some("auto_reviewer"))
        .map(|child| child.task_id)
        .collect::<Vec<_>>();
    let unaccepted_after_first = harness
        .store()
        .task_results_unaccepted_in_scope(&identity.session_id, &identity.branch_id)
        .unwrap_or_default()
        .into_iter()
        .map(|row| row.task_id)
        .collect::<Vec<_>>();
    let second = {
        provider.begin_turn("turn:second");
        run_turn(
            &harness,
            "turn:second",
            &format!("submission:{label}-second"),
            "say hello",
        )
        .await
    };
    TwoTurnCase {
        harness,
        root: root.clone(),
        provider,
        first,
        second,
        reviewers,
        unaccepted_after_first,
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_clean_auto_review_settles_in_its_turn_and_does_not_reenter_the_next_one() {
    let case = two_turn_case(
        "clean",
        &[CLEAN_REPORT],
        |workspace| {
            (
                vec![
                    write_turn(workspace, "first", 0),
                    route_text("draft"),
                    route_text("extra-round-in-turn-one"),
                ],
                vec![route_text("second"), route_text("extra-round-in-turn-two")],
            )
        },
        true,
    )
    .await;
    assert_eq!(case.first.answer, "draft", "{:?}", case.first.reason_codes);
    assert_eq!(
        case.first.terminal_state,
        TerminalState::DeliveredUnverified
    );
    assert!(
        case.first_contains(REVIEW_BRIEF),
        "the automatic reviewer really ran in the first turn"
    );
    assert!(
        !case.first_contains(ADJUDICATION_ANCHOR),
        "a report with zero findings has nothing to adjudicate and must not open another round"
    );
    assert_eq!(
        case.reviewers.len(),
        1,
        "one automatic reviewer ran: {:?}",
        case.reviewers
    );
    let model_reviewer = case
        .harness
        .store()
        .task_children("turn:first")
        .unwrap()
        .into_iter()
        .find(|child| {
            child.origin.as_deref() == Some("model_task_spawn")
                && !child.task_id.starts_with("task:fixture-model-delegation:")
        })
        .expect("the model-spawned reviewer child is recorded")
        .task_id;
    assert!(
        case.unaccepted_after_first
            .iter()
            .any(|row| row == &model_reviewer),
        "the model-spawned reviewer's result was never shown to the model: {model_reviewer}; \
         children={:?}; unread={:?}",
        case.harness.store().task_children("turn:first").unwrap(),
        case.unaccepted_after_first,
    );
    assert!(
        case.second_contains(CHILD_HEADING) && case.second_contains("child finished"),
        "an ordinary child result still travels to the next turn"
    );
    assert!(
        case.second_contains(&model_reviewer),
        "a model-spawned reviewer is an ordinary subtask: its unread result still travels"
    );
    case.assert_no_reviewer_reinjection();
    assert_eq!(
        case.second.answer, "second",
        "{:?}",
        case.second.reason_codes
    );
    case.finish();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_clean_auto_review_with_unchecked_items_writes_no_review_note_and_still_settles() {
    let report_with_unchecked = r#"{"verdict":"no_gap","findings":[],"unchecked":["u-only-claim"],"nextCheck":["n-only-check"]}"#;
    let case = two_turn_case(
        "clean-unchecked-no-note",
        &[report_with_unchecked],
        |workspace| {
            (
                vec![
                    write_turn(workspace, "first", 0),
                    route_text("draft"),
                    route_text("unexpected-extra-round"),
                ],
                vec![route_text("second"), route_text("extra-second")],
            )
        },
        false,
    )
    .await;
    assert_eq!(case.first.answer, "draft", "{:?}", case.first.reason_codes);
    assert_eq!(
        case.second.answer, "second",
        "{:?}",
        case.second.reason_codes
    );
    assert_eq!(case.reviewers.len(), 1, "one automatic reviewer really ran");
    assert!(
        !case.first_contains(ADJUDICATION_ANCHOR),
        "top-level unchecked/nextCheck must not open a mandatory adjudication round"
    );
    let identity = case.harness.instance_identity();
    let events = case
        .harness
        .store()
        .read_all_events(&identity.session_id, &identity.branch_id)
        .unwrap();
    let review_notes = events
        .iter()
        .filter(|event| event.category == pet_kernel::event::Category::UserIntent)
        .filter(|event| {
            event
                .payload
                .pointer("/applicationSource/machine/subtype")
                .and_then(serde_json::Value::as_str)
                == Some("fish-review")
        })
        .count();
    assert_eq!(
        review_notes, 0,
        "a clean structured Proceed has no adjudication round to consume a fish-review note"
    );
    let second_reviewers = case
        .harness
        .store()
        .task_children("turn:second")
        .unwrap_or_default()
        .into_iter()
        .filter(|child| child.origin.as_deref() == Some("auto_reviewer"))
        .count();
    assert_eq!(
        second_reviewers, 0,
        "the clean review marked the candidate reviewed; turn two must not re-review it"
    );
    case.assert_no_reviewer_reinjection();
    assert!(
        !case.second_contains(REVIEW_NOTE),
        "turn two history must not carry an unconsumed review note"
    );
    case.finish();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_rejected_auto_review_finding_settles_and_does_not_reenter_the_next_turn() {
    let case = two_turn_case(
        "rejected",
        &[GAPS_REPORT],
        |workspace| {
            (
                vec![
                    write_turn(workspace, "first", 0),
                    route_text("draft"),
                    route_text(CHECKPOINT_REJECTED),
                    route_text("extra-round-in-turn-one"),
                ],
                vec![route_text("second"), route_text("extra-round-in-turn-two")],
            )
        },
        false,
    )
    .await;
    assert_eq!(case.first.answer, "draft", "{:?}", case.first.reason_codes);
    assert!(
        case.first_contains(ADJUDICATION_ANCHOR),
        "the findings were handed to the stop checkpoint for per-finding adjudication"
    );
    assert!(
        case.first_contains(REVIEW_CLAIM),
        "the checkpoint saw the actual finding, not a paraphrase"
    );
    assert!(
        case.first_contains(REVIEW_NOTE),
        "the review note is the durable consumer evidence for the adjudicated report"
    );
    assert_eq!(case.reviewers.len(), 1, "one automatic reviewer ran");
    assert!(
        !case.first_contains(CHILD_HEADING),
        "the adjudication round must carry the findings once, not also as a subtask result"
    );
    assert!(
        !case.second_contains(CHILD_HEADING),
        "a settled, adjudicated review must not be offered as an unread subtask result"
    );
    case.assert_no_reviewer_reinjection();
    assert_eq!(
        case.second.answer, "second",
        "{:?}",
        case.second.reason_codes
    );
    case.finish();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_out_of_scope_auto_review_finding_settles_and_does_not_reenter_the_next_turn() {
    let case = two_turn_case(
        "out-of-scope",
        &[GAPS_REPORT],
        |workspace| {
            (
                vec![
                    write_turn(workspace, "first", 0),
                    route_text("draft"),
                    route_text(CHECKPOINT_OUT_OF_SCOPE),
                    route_text("extra-round-in-turn-one"),
                ],
                vec![route_text("second"), route_text("extra-round-in-turn-two")],
            )
        },
        false,
    )
    .await;
    assert_eq!(case.first.answer, "draft", "{:?}", case.first.reason_codes);
    assert!(
        case.first_contains(ADJUDICATION_ANCHOR),
        "the findings were handed to the stop checkpoint for per-finding adjudication"
    );
    assert!(
        case.first_contains(REVIEW_NOTE),
        "the review note is the durable consumer evidence for the adjudicated report"
    );
    assert_eq!(case.reviewers.len(), 1, "one automatic reviewer ran");
    assert!(
        !case.first_contains(CHILD_HEADING),
        "the adjudication round must carry the findings once, not also as a subtask result"
    );
    assert!(
        !case.second_contains(CHILD_HEADING),
        "an out_of_scope review must not be offered as an unread subtask result later"
    );
    case.assert_no_reviewer_reinjection();
    assert_eq!(
        case.second.answer, "second",
        "{:?}",
        case.second.reason_codes
    );
    case.finish();
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_confirmed_auto_review_finding_is_reworked_and_never_reenters_the_next_turn() {
    let case = two_turn_case(
        "confirmed",
        &[GAPS_REPORT, CLEAN_REPORT],
        |workspace| {
            (
                vec![
                    write_turn(workspace, "first", 0),
                    route_text("draft"),
                    route_text(CHECKPOINT_CONFIRMED),
                    write_turn(workspace, "first 2026-12-20", 1),
                    route_text("revised"),
                    route_text("extra-round-in-turn-one"),
                ],
                vec![route_text("second"), route_text("extra-round-in-turn-two")],
            )
        },
        false,
    )
    .await;
    assert_eq!(
        case.first.answer, "revised",
        "{:?}",
        case.first.reason_codes
    );
    assert!(
        case.first_contains(ADJUDICATION_ANCHOR) && case.first_contains(REVIEW_CLAIM),
        "the confirmed finding drove the rework through the adjudication record"
    );
    assert_eq!(
        case.reviewers.len(),
        2,
        "the rework invalidated the first review and ran a second: {:?}",
        case.reviewers
    );
    assert!(
        !case.first_contains(CHILD_HEADING),
        "the rework round after a confirmed finding must not also carry the review as a subtask          result"
    );
    assert!(
        !case.second_contains(CHILD_HEADING),
        "both settled reviews must stay out of the next turn's subtask block"
    );
    case.assert_no_reviewer_reinjection();
    assert_eq!(
        case.second.answer, "second",
        "{:?}",
        case.second.reason_codes
    );
    case.finish();
}

// ---------------------------------------------------------------------------
// Host execution facts and original-baseline pre-image reach the automatic reviewer.
// ---------------------------------------------------------------------------

struct ReviewInputRoute {
    limits: ModelLimits,
    parent: Mutex<VecDeque<ProviderOutcome>>,
    requests: Mutex<Vec<ProviderRequest>>,
    review_reply: String,
}

impl ReviewInputRoute {
    fn new(turns: Vec<ProviderOutcome>, review_reply: &str) -> ReviewInputRoute {
        ReviewInputRoute {
            limits: ModelLimits::declared(131_072, 8_192).expect("limits"),
            parent: Mutex::new(turns.into()),
            requests: Mutex::new(Vec::new()),
            review_reply: review_reply.to_string(),
        }
    }

    fn requests(&self) -> Vec<ProviderRequest> {
        self.requests.lock().expect("requests").clone()
    }

    fn reviewer_text(&self) -> String {
        self.requests()
            .iter()
            .find(|request| {
                request
                    .messages
                    .iter()
                    .any(|message| message.text.contains(REVIEW_BRIEF))
            })
            .map(|request| {
                request
                    .messages
                    .iter()
                    .map(|message| message.text.as_str())
                    .collect::<Vec<_>>()
                    .join("\n")
            })
            .expect("automatic reviewer request was sent")
    }

    fn parent_request_count(&self) -> usize {
        self.requests()
            .iter()
            .filter(|request| {
                !request
                    .messages
                    .iter()
                    .any(|message| message.text.contains(REVIEW_BRIEF))
            })
            .count()
    }
}

impl Provider for ReviewInputRoute {
    fn provider_id(&self) -> &str {
        "provider:review-input"
    }
    fn default_model_id(&self) -> &str {
        "model:review-input"
    }
    fn model_limits(&self) -> Option<ModelLimits> {
        Some(self.limits)
    }
    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        Some(ModelCapabilities::declared(
            self.limits,
            CapabilityState::Unsupported,
            CapabilityState::Supported,
            CapabilityState::Unknown,
        ))
    }
    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.requests
            .lock()
            .expect("requests")
            .push(request.clone());
        let joined = request
            .messages
            .iter()
            .map(|message| message.text.as_str())
            .collect::<Vec<_>>()
            .join("\n");
        let outcome = if joined.contains(REVIEW_BRIEF) {
            route_text(&self.review_reply)
        } else if joined.contains("You are the Planner role")
            || joined.contains("You are the Reviewer role")
        {
            route_text("child finished")
        } else {
            self.parent
                .lock()
                .expect("parent script")
                .pop_front()
                .unwrap_or_else(|| route_text("final"))
        };
        Box::pin(async move {
            if !outcome.text.is_empty() {
                sink.on_text(&outcome.text);
            }
            for call in &outcome.tool_calls {
                sink.on_tool_call(call.clone());
            }
            sink.on_usage(outcome.usage.clone());
            Ok(outcome)
        })
    }
}

async fn run_review_input_turn(
    label: &str,
    turns: impl FnOnce(&Path) -> Vec<ProviderOutcome>,
) -> (
    pet_loop::TurnReport,
    Arc<Harness>,
    Arc<ReviewInputRoute>,
    PathBuf,
    PathBuf,
) {
    let root = std::env::temp_dir().join(format!(
        "fish-review-input-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();
    let provider = Arc::new(ReviewInputRoute::new(turns(&workspace), CLEAN_REPORT));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.workflow = ApprovalPolicy::Allow;
    config.task_children = 2;
    config.loop_config.mode = PermissionMode::Interactive;
    config.loop_config.interactive = true;
    config.loop_config.ui_available = true;
    config.loop_config.turn_checkpoints = false;
    config.loop_config.budget.max_model_requests = Some(16);
    let harness = Arc::new(
        Harness::open(config)
            .unwrap()
            .with_provider(provider.clone()),
    );
    harness
        .store()
        .config_patch(pet_store::ConfigPatchRequest {
            namespace: ConfigService::CONNECTIONS.into(),
            expected_revision: None,
            document: json!({"fishSchool":{"enabled":true}}),
            fingerprint: json!({"test":label}),
            mutation_id: "mutation:school".into(),
            activation: pet_store::Activation::Applied,
        })
        .unwrap();
    let turn = format!("turn:{label}");
    seed_model_delegation(
        harness.store(),
        &harness.instance_identity().session_id,
        &turn,
    );
    let submission = format!("submission:{label}");
    let payload = json!({"text":"produce and verify the deliverable"});
    let report = tokio::time::timeout(
        Duration::from_secs(30),
        harness.run_once(
            harness.instance_identity().with_turn(&turn),
            &submission,
            &payload,
            TurnControl {
                cancel: CancelToken::new(),
                display: Arc::new(NullDisplay),
                approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                steering: Arc::new(SharedSteering::new()),
            },
        ),
    )
    .await
    .expect("turn finishes within timeout")
    .expect("turn runs");
    (report, harness, provider, root, workspace)
}

fn recursive_files(root: &Path) -> Vec<PathBuf> {
    let mut files = Vec::new();
    let Ok(entries) = std::fs::read_dir(root) else {
        return files;
    };
    for entry in entries.flatten() {
        let path = entry.path();
        if path.is_dir() {
            files.extend(recursive_files(&path));
        } else {
            files.push(path);
        }
    }
    files
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn auto_reviewer_sees_host_executed_command_facts_instead_of_not_executed_noise() {
    let (report, harness, provider, root, _workspace) =
        run_review_input_turn("s10-host-observations", |workspace| {
        let script = if cfg!(windows) {
            let path = workspace.join("pytest_stub.cmd");
            std::fs::write(
                &path,
                "@echo off\r\nchcp 65001 >nul\r\necho collected 2 items\r\necho 2 passed in 0.01s\r\nexit /b 0\r\n",
            )
            .expect("helper script");
            json!({"program":"cmd","args":["/c", pet_kernel::paths::native_path(&pet_kernel::paths::display_path(&path))]})
        } else {
            let path = workspace.join("pytest_stub.sh");
            std::fs::write(&path, "printf 'collected 2 items\\n2 passed in 0.01s\\n'\n")
                .expect("helper script");
            json!({"program":"sh","args":[pet_kernel::paths::native_path(&pet_kernel::paths::display_path(&path))]})
        };
        vec![
            routed_turn(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 0,
                    tool_name: "fs.write".into(),
                    arguments: json!({
                        "path": pet_kernel::paths::display_path(&workspace.join("test_calc.py")),
                        "content": "def test_price():\n    assert True\n",
                    }),
                }],
            ),
            routed_turn(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 0,
                    tool_name: "exec.run".into(),
                    arguments: script,
                }],
            ),
            route_text("draft"),
        ]
    })
    .await;

    let text = provider.reviewer_text();
    assert!(
        text.contains("\"hostObservations\""),
        "reviewer inputs must carry the host execution ledger: {text}"
    );
    assert!(
        text.contains("\"argv\""),
        "host execution facts must name argv: {text}"
    );
    assert!(
        text.contains("\"cwd\""),
        "host execution facts must name cwd: {text}"
    );
    assert!(
        text.contains("\"exitCode\":0"),
        "ipytest-like stub exited 0 and the reviewer must see it: {text}"
    );
    assert!(
        text.contains("\"outcome\":\"succeeded\""),
        "host execution outcome must be visible: {text}"
    );
    assert!(
        text.contains("\"outputDigest\":\"sha256:"),
        "host output digest must be visible: {text}"
    );
    assert!(
        text.contains("\"outputPreview\"") && text.contains("2 passed"),
        "bounded output preview must include the pytest output: {text}"
    );
    assert!(
        text.contains("\"verificationCandidate\":true"),
        "a successful exec.run that can verify the turn must be marked: {text}"
    );
    assert!(
        text.contains("不是目标完成结论"),
        "host facts must be framed as raw observations, not a completion verdict: {text}"
    );
    assert!(
        text.contains("不得写成“未执行”"),
        "the reviewer brief must forbid calling host-executed commands unexecuted: {text}"
    );
    assert!(
        text.contains("仍可") && text.contains("覆盖"),
        "the reviewer may still question whether the executed command covers the goal: {text}"
    );
    assert!(
        text.contains("allowedPaths")
            && text.contains("父目录")
            && text.contains("list/search")
            && text.contains("省略 allowedPaths"),
        "the reviewer brief must state the allowedPaths file-vs-directory rule explicitly: {text}"
    );
    assert!(
        text.contains("applies=false") && text.contains("不是缺失证据"),
        "the reviewer brief must say applies=false is not missing evidence: {text}"
    );
    assert!(
        text.contains("hostVerification"),
        "the reviewer brief must name the optional formal verification field: {text}"
    );
    assert_eq!(report.answer.trim(), "draft");
    drop(harness);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn auto_reviewer_reads_original_baseline_for_in_place_overwrite() {
    let original = "原始笔记\n负责人：张三\n数字 42\n";
    let (report, harness, provider, root, workspace) =
        run_review_input_turn("s9-original-baseline", move |workspace| {
            let note = workspace.join("notes.md");
            std::fs::write(&note, original).expect("seed original note");
            vec![
                routed_turn(
                    FinishReason::ToolUse,
                    "",
                    vec![ToolCallDraft {
                        call_index: 0,
                        tool_name: "fs.write".into(),
                        arguments: json!({
                            "path": pet_kernel::paths::display_path(&note),
                            "content": "中间版本\n负责人：李四\n数字 43\n",
                        }),
                    }],
                ),
                routed_turn(
                    FinishReason::ToolUse,
                    "",
                    vec![ToolCallDraft {
                        call_index: 0,
                        tool_name: "fs.write".into(),
                        arguments: json!({
                            "path": pet_kernel::paths::display_path(&note),
                            "content": "更新笔记\n负责人：王五\n数字 44\n",
                        }),
                    }],
                ),
                route_text("draft"),
            ]
        })
        .await;

    let text = provider.reviewer_text();
    let digest = pet_kernel::canonical::sha256_digest(original.as_bytes());
    assert!(
        text.contains("\"originalBaseline\""),
        "reviewer inputs must include originalBaseline: {text}"
    );
    assert!(
        text.contains(&digest),
        "originalBaseline must carry the first-version digest {digest}: {text}"
    );
    assert!(
        text.contains("\"state\":\"captured\""),
        "existing file baseline is captured: {text}"
    );
    assert!(
        text.contains("\"inPlace\":true"),
        "overwriting an existing file must be marked inPlace: {text}"
    );
    assert!(
        text.contains("原地写回本身不是缺陷"),
        "the brief must say in-place write-back is not itself a defect: {text}"
    );
    assert!(
        text.contains("对照") && text.contains("事实"),
        "the brief must require checking facts against the baseline: {text}"
    );
    assert!(
        text.contains("\"applies\":false"),
        "plain text note is not a browser deliverable; independent probe is not applicable: {text}"
    );
    assert!(
        text.contains("applies=false") && text.contains("不是缺失证据"),
        "applies=false must be explained as not applicable, not missing evidence: {text}"
    );

    let evidence_root = workspace.join(".dsh-delivery-evidence");
    let files = recursive_files(&evidence_root);
    let baseline_file = files
        .iter()
        .find(|path| {
            std::fs::read(path)
                .map(|bytes| bytes == original.as_bytes())
                .unwrap_or(false)
        })
        .unwrap_or_else(|| {
            panic!(
                "a readable first-version baseline file must exist under .dsh-delivery-evidence; files={files:?}"
            )
        });
    let baseline_display = pet_kernel::paths::display_path(baseline_file);
    assert!(
        text.contains(&baseline_display),
        "reviewer inputs must name the read-only baseline path {baseline_display}: {text}"
    );
    let children = harness
        .store()
        .task_children(&report.turn_id)
        .expect("children");
    let reviewer = children
        .iter()
        .find(|child| child.origin.as_deref() == Some("auto_reviewer"))
        .expect("auto reviewer child row");
    assert!(
        reviewer.allowed_paths.iter().any(|allowed| {
            let key = allowed.replace('\\', "/").to_lowercase();
            key.contains(".dsh-delivery-evidence")
        }),
        "the read-only evidence directory must be in reviewer allowed_paths: {:?}",
        reviewer.allowed_paths
    );
    assert!(
        provider.parent_request_count() == 3,
        "applies=false must not inject probe unchecked/nextCheck adjudication: requests={}",
        provider.parent_request_count()
    );
    drop(harness);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn auto_reviewer_marks_a_new_file_baseline_missing() {
    let (report, harness, provider, root, workspace) =
        run_review_input_turn("new-file-missing", |workspace| {
            let note = workspace.join("notes.md");
            vec![
                routed_turn(
                    FinishReason::ToolUse,
                    "",
                    vec![ToolCallDraft {
                        call_index: 0,
                        tool_name: "fs.write".into(),
                        arguments: json!({
                            "path": pet_kernel::paths::display_path(&note),
                            "content": "first draft\n",
                        }),
                    }],
                ),
                routed_turn(
                    FinishReason::ToolUse,
                    "",
                    vec![ToolCallDraft {
                        call_index: 0,
                        tool_name: "fs.write".into(),
                        arguments: json!({
                            "path": pet_kernel::paths::display_path(&note),
                            "content": "second draft\n",
                        }),
                    }],
                ),
                route_text("draft"),
            ]
        })
        .await;

    let text = provider.reviewer_text();
    assert!(
        text.contains("\"originalBaseline\""),
        "new file still gets an originalBaseline entry: {text}"
    );
    assert!(
        text.contains("\"state\":\"missing\""),
        "a file absent before the first write is explicitly Missing: {text}"
    );
    assert!(
        text.contains("\"inPlace\":false"),
        "a new file is not inPlace: {text}"
    );
    assert!(
        text.contains("\"baselinePath\":null"),
        "Missing has no readable baseline copy: {text}"
    );
    let mut candidates: Vec<usize> = text.match_indices("{\"").map(|(idx, _)| idx).collect();
    let mut parsed_inputs = None;
    while let Some(idx) = candidates.pop() {
        let mut stream =
            serde_json::Deserializer::from_str(&text[idx..]).into_iter::<serde_json::Value>();
        if let Some(Ok(value)) = stream.next() {
            if value.get("userGoal").is_some() && value.get("changedPaths").is_some() {
                parsed_inputs = Some(value);
                break;
            }
        }
    }
    let inputs = parsed_inputs.expect("reviewer inputs JSON parsed");
    let target_path = pet_kernel::paths::display_path(&workspace.join("notes.md"));
    let baseline_json = serde_json::to_string(&inputs["originalBaseline"]).unwrap();
    let baseline_contents_json =
        serde_json::to_string(&inputs["originalBaselineContents"]).unwrap();
    assert!(
        !baseline_json.contains("first draft") && !baseline_json.contains("second draft"),
        "current file contents are not smuggled into originalBaseline: {baseline_json}"
    );
    assert!(
        !baseline_contents_json.contains("first draft")
            && !baseline_contents_json.contains("second draft"),
        "missing-baseline file body is not smuggled into originalBaselineContents: {baseline_contents_json}"
    );
    assert!(
        inputs["originalBaselineContents"]
            .as_array()
            .is_some_and(|items| !items
                .iter()
                .any(|item| item["path"].as_str() == Some(target_path.as_str()))),
        "missing-baseline path gets no inline baseline content entry: {inputs}"
    );
    assert!(
        inputs["currentFileSnapshots"]
            .as_array()
            .is_some_and(|items| items
                .iter()
                .any(|item| item["path"].as_str() == Some(target_path.as_str())
                    && item["content"].as_str() == Some("second draft\n"))),
        "current content is carried only by the explicit current snapshot field: {inputs}"
    );
    drop(harness);
    let _ = std::fs::remove_dir_all(root);
    let _ = report;
}

// ---------------------------------------------------------------------------
// K32 reviewer evidence directory ownership, link safety and lifecycle.
// ---------------------------------------------------------------------------

fn k32_write_run_marker(dir: &Path, state: &str) {
    std::fs::write(
        dir.join(".dsh-review-run.json"),
        json!({
            "schema": "dsh-review-evidence-run/1",
            "state": state,
            "pid": std::process::id(),
        })
        .to_string(),
    )
    .unwrap();
}

fn k32_marker_state(dir: &Path) -> Option<String> {
    let raw = std::fs::read_to_string(dir.join(".dsh-review-run.json")).ok()?;
    let value: serde_json::Value = serde_json::from_str(&raw).ok()?;
    (value["schema"] == json!("dsh-review-evidence-run/1"))
        .then(|| value["state"].as_str().map(str::to_string))
        .flatten()
}

fn k32_run_dirs(evidence_root: &Path) -> Vec<PathBuf> {
    let mut dirs: Vec<PathBuf> = std::fs::read_dir(evidence_root)
        .map(|entries| {
            entries
                .flatten()
                .map(|entry| entry.path())
                .filter(|path| {
                    if !path.is_dir() {
                        return false;
                    }
                    path.file_name()
                        .and_then(|name| name.to_str())
                        .is_some_and(|name| {
                            name.starts_with("review-baseline-") || name.starts_with("run-")
                        })
                })
                .collect()
        })
        .unwrap_or_default();
    dirs.sort();
    dirs
}

fn k32_snapshot_tree(root: &Path) -> Vec<(String, Option<Vec<u8>>)> {
    let mut out = Vec::new();
    fn walk(base: &Path, dir: &Path, out: &mut Vec<(String, Option<Vec<u8>>)>) {
        for entry in std::fs::read_dir(dir).unwrap().flatten() {
            let path = entry.path();
            let rel = path
                .strip_prefix(base)
                .unwrap()
                .to_string_lossy()
                .replace('\\', "/");
            let meta = std::fs::symlink_metadata(&path).unwrap();
            if meta.file_type().is_symlink() {
                out.push((rel, None));
            } else if meta.is_dir() {
                out.push((rel, None));
                walk(base, &path, out);
            } else {
                out.push((rel, Some(std::fs::read(&path).unwrap())));
            }
        }
    }
    walk(root, root, &mut out);
    out.sort_by(|a, b| a.0.cmp(&b.0));
    out
}

fn k32_make_dir_link(link: &Path, target: &Path) {
    #[cfg(windows)]
    {
        let output = std::process::Command::new("cmd")
            .arg("/c")
            .arg("mklink")
            .arg("/J")
            .arg(link)
            .arg(target)
            .output()
            .expect("run mklink /J");
        assert!(
            output.status.success(),
            "mklink /J failed: {}",
            String::from_utf8_lossy(&output.stderr)
        );
    }
    #[cfg(not(windows))]
    {
        std::os::unix::fs::symlink(target, link).expect("create symlink");
    }
}

fn k32_unlink_dir_link(link: &Path) {
    #[cfg(windows)]
    {
        std::fs::remove_dir(link).expect("remove junction");
    }
    #[cfg(not(windows))]
    {
        std::fs::remove_file(link).expect("remove symlink");
    }
}

async fn k32_run_turn(harness: &Harness, label: &str, index: usize) -> pet_loop::TurnReport {
    let turn = format!("turn:{label}-{index}");
    seed_model_delegation(
        harness.store(),
        &harness.instance_identity().session_id,
        &turn,
    );
    let submission = format!("submission:{label}-{index}");
    tokio::time::timeout(
        Duration::from_secs(45),
        harness.run_once(
            harness.instance_identity().with_turn(&turn),
            &submission,
            &json!({"text":"produce and verify the deliverable"}),
            TurnControl {
                cancel: CancelToken::new(),
                display: Arc::new(NullDisplay),
                approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                steering: Arc::new(SharedSteering::new()),
            },
        ),
    )
    .await
    .expect("turn finishes within timeout")
    .expect("turn runs")
}

fn k32_inputs_from_text(text: &str) -> Option<serde_json::Value> {
    let mut candidates: Vec<usize> = text.match_indices("{\"").map(|(idx, _)| idx).collect();
    while let Some(idx) = candidates.pop() {
        let mut stream =
            serde_json::Deserializer::from_str(&text[idx..]).into_iter::<serde_json::Value>();
        if let Some(Ok(value)) = stream.next() {
            if value.get("userGoal").is_some() && value.get("changedPaths").is_some() {
                return Some(value);
            }
        }
    }
    None
}

fn k32_last_reviewer_inputs(provider: &ReviewInputRoute) -> Option<serde_json::Value> {
    for request in provider.requests().into_iter().rev() {
        if !request
            .messages
            .iter()
            .any(|message| message.text.contains(REVIEW_BRIEF))
        {
            continue;
        }
        for message in request.messages.iter().rev() {
            if let Some(value) = k32_inputs_from_text(&message.text) {
                return Some(value);
            }
        }
    }
    None
}

fn k32_auto_reviewer_allowed_paths(harness: &Harness, turn_id: &str) -> Vec<Vec<String>> {
    harness
        .store()
        .task_children(turn_id)
        .unwrap()
        .into_iter()
        .filter(|child| child.origin.as_deref() == Some("auto_reviewer"))
        .map(|child| child.allowed_paths)
        .collect()
}

async fn k32_open_harness_for_workspace(
    label: &str,
    workspace: &Path,
    store_root: &Path,
    turns: Vec<ProviderOutcome>,
    configure: impl FnOnce(&mut HarnessConfig),
) -> (Arc<Harness>, Arc<ReviewInputRoute>) {
    let provider = Arc::new(ReviewInputRoute::new(turns, CLEAN_REPORT));
    let mut config = HarnessConfig::new(store_root, workspace);
    config.workflow = ApprovalPolicy::Allow;
    config.task_children = 2;
    config.loop_config.mode = PermissionMode::Interactive;
    config.loop_config.interactive = true;
    config.loop_config.ui_available = true;
    config.loop_config.turn_checkpoints = false;
    config.loop_config.budget.max_model_requests = Some(32);
    configure(&mut config);
    let harness = Arc::new(
        Harness::open(config)
            .unwrap()
            .with_provider(provider.clone()),
    );
    harness
        .store()
        .config_patch(pet_store::ConfigPatchRequest {
            namespace: ConfigService::CONNECTIONS.into(),
            expected_revision: None,
            document: json!({"fishSchool":{"enabled":true}}),
            fingerprint: json!({"test":label}),
            mutation_id: format!("mutation:school:{label}"),
            activation: pet_store::Activation::Applied,
        })
        .unwrap();
    (harness, provider)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn k32_pure_text_reviews_bound_baseline_copies() {
    let total = 12usize;
    let root = std::env::temp_dir().join(format!(
        "fish-review-k32-pure-text-bound-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();
    let note = workspace.join("notes.md");
    std::fs::write(&note, "version-0").unwrap();
    let mut script = Vec::new();
    for index in 0..total {
        script.push(routed_turn(
            FinishReason::ToolUse,
            "",
            vec![ToolCallDraft {
                call_index: 0,
                tool_name: "fs.write".into(),
                arguments: json!({
                    "path": pet_kernel::paths::display_path(&note),
                    "content": format!("version-{}", index + 1),
                }),
            }],
        ));
        script.push(route_text("draft"));
    }
    let (harness, _provider) = k32_open_harness_for_workspace(
        "pure-text-bound",
        &workspace,
        &root.join("store"),
        script,
        |_| {},
    )
    .await;

    let evidence_root = workspace.join(".dsh-delivery-evidence");
    let user_notes = evidence_root.join("user-notes");
    std::fs::create_dir_all(&user_notes).unwrap();
    std::fs::write(user_notes.join("keep.txt"), "user keep").unwrap();

    for index in 0..total {
        k32_run_turn(&harness, "pure-text-bound", index).await;
    }

    let run_dirs = k32_run_dirs(&evidence_root)
        .into_iter()
        .filter(|dir| {
            dir.file_name()
                .and_then(|name| name.to_str())
                .is_some_and(|name| name.starts_with("review-baseline-"))
        })
        .collect::<Vec<_>>();
    assert!(
        user_notes.join("keep.txt").is_file(),
        "user-notes/keep.txt must survive repeated pure-text reviews"
    );
    assert!(
        run_dirs.len() <= 8,
        "pure-text reviews must recycle finished baseline runs down to keep<=8, found {}: {run_dirs:?}",
        run_dirs.len()
    );
    for dir in &run_dirs {
        assert_ne!(
            k32_marker_state(dir).as_deref(),
            Some("active"),
            "completed pure-text review must leave no run marked active: {dir:?}"
        );
    }

    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn k32_probe_unavailable_reclaims_finished_runs_and_keeps_current_evidence() {
    let root = std::env::temp_dir().join(format!(
        "fish-review-k32-probe-unavail-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();
    let html = workspace.join("index.html");
    std::fs::write(&html, "<!doctype html><html><body>v0</body></html>").unwrap();
    let provider_script = vec![
        routed_turn(
            FinishReason::ToolUse,
            "",
            vec![ToolCallDraft {
                call_index: 0,
                tool_name: "fs.write".into(),
                arguments: json!({
                    "path": pet_kernel::paths::display_path(&html),
                    "content": "<!doctype html><html><body>v1</body></html>",
                }),
            }],
        ),
        route_text("draft"),
    ];
    let (harness, provider) = k32_open_harness_for_workspace(
        "probe-unavail",
        &workspace,
        &root.join("store"),
        provider_script,
        |config| {
            config.loop_config.budget.max_wall_clock_ms = 200_000;
            config.loop_config.wall_clock_explicit = true;
        },
    )
    .await;

    let evidence_root = workspace.join(".dsh-delivery-evidence");
    std::fs::create_dir_all(&evidence_root).unwrap();
    for index in 0..12 {
        let dir = evidence_root.join(format!("review-baseline-pre-{index:02}"));
        std::fs::create_dir_all(&dir).unwrap();
        k32_write_run_marker(&dir, "finished");
        std::thread::sleep(std::time::Duration::from_millis(4));
    }

    let report = k32_run_turn(&harness, "probe-unavail", 0).await;
    let inputs = k32_last_reviewer_inputs(&provider).expect("reviewer spawned");
    assert_eq!(
        inputs["independentDeliveryEvidence"]["reasonCode"],
        json!("insufficient_review_budget"),
        "expected probe unavailable via budget branch: {}",
        inputs["independentDeliveryEvidence"]
    );
    let run_dirs = k32_run_dirs(&evidence_root);
    assert!(
        run_dirs.len() <= 8,
        "probe-unavailable path must also prune finished host runs to <=8, got {}: {run_dirs:?}",
        run_dirs.len()
    );
    let baseline_path = inputs["originalBaseline"][0]["baselinePath"]
        .as_str()
        .expect("current baseline copy remains readable");
    assert!(
        Path::new(baseline_path).is_file(),
        "prune must not delete the current review's evidence before reviewer finishes: {baseline_path}"
    );
    for dir in &run_dirs {
        assert_ne!(
            k32_marker_state(dir).as_deref(),
            Some("active"),
            "no run dir may remain active after review settled: {dir:?}"
        );
    }

    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
    let _ = report;
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn k32_spawn_failure_reclaims_finished_baseline_runs() {
    let root = std::env::temp_dir().join(format!(
        "fish-review-k32-spawn-fail-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();
    let note = workspace.join("notes.md");
    std::fs::write(&note, "original").unwrap();
    let provider = Arc::new(ReviewInputRoute::new(
        vec![
            routed_turn(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 0,
                    tool_name: "fs.write".into(),
                    arguments: json!({
                        "path": pet_kernel::paths::display_path(&note),
                        "content": "updated",
                    }),
                }],
            ),
            route_text("draft"),
        ],
        CLEAN_REPORT,
    ));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.workflow = ApprovalPolicy::Allow;
    config.task_children = 2;
    config.loop_config.mode = PermissionMode::Interactive;
    config.loop_config.interactive = true;
    config.loop_config.ui_available = true;
    config.loop_config.turn_checkpoints = false;
    config.loop_config.budget.max_model_requests = Some(32);
    let harness = Arc::new(
        Harness::open(config)
            .unwrap()
            .with_provider(provider.clone()),
    );
    harness
        .store()
        .config_patch(pet_store::ConfigPatchRequest {
            namespace: ConfigService::CONNECTIONS.into(),
            expected_revision: None,
            document: json!({"fishSchool":{"enabled":true}}),
            fingerprint: json!({"test":"spawn-fail"}),
            mutation_id: "mutation:school:spawn-fail".into(),
            activation: pet_store::Activation::Applied,
        })
        .unwrap();
    harness
        .store()
        .config_patch(pet_store::ConfigPatchRequest {
            namespace: pet_harness::config_service::EXECUTION_NAMESPACE.into(),
            expected_revision: None,
            document: json!({"taskChildren": 0}),
            fingerprint: json!({"test":"spawn-fail-cap"}),
            mutation_id: "mutation:execution:spawn-fail-cap".into(),
            activation: pet_store::Activation::Applied,
        })
        .unwrap();

    let evidence_root = workspace.join(".dsh-delivery-evidence");
    let user_notes = evidence_root.join("user-notes");
    std::fs::create_dir_all(&user_notes).unwrap();
    std::fs::write(user_notes.join("keep.txt"), "keep").unwrap();
    for index in 0..10 {
        let dir = evidence_root.join(format!("review-baseline-seed-{index:02}"));
        std::fs::create_dir_all(&dir).unwrap();
        k32_write_run_marker(&dir, "finished");
        std::thread::sleep(std::time::Duration::from_millis(4));
    }

    let report = k32_run_turn(&harness, "spawn-fail", 0).await;
    assert!(
        k32_auto_reviewer_allowed_paths(&harness, &report.turn_id).is_empty(),
        "fixture must actually fail reviewer spawn"
    );
    let run_dirs = k32_run_dirs(&evidence_root);
    assert!(
        run_dirs.len() <= 8,
        "spawn failure path must prune finished host baseline runs to <=8, got {}: {run_dirs:?}",
        run_dirs.len()
    );
    assert!(user_notes.join("keep.txt").is_file());
    for dir in &run_dirs {
        assert_ne!(
            k32_marker_state(dir).as_deref(),
            Some("active"),
            "a failed spawn must not leave its baseline run marked active: {dir:?}"
        );
    }

    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn k32_junction_evidence_root_keeps_review_and_never_touches_outside() {
    let root = std::env::temp_dir().join(format!(
        "fish-review-k32-junction-e2e-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let workspace = root.join("workspace");
    let outside = root.join("outside");
    std::fs::create_dir_all(&workspace).unwrap();
    std::fs::create_dir_all(&outside).unwrap();
    let html = workspace.join("index.html");
    std::fs::write(
        &html,
        "<!doctype html><html><body>original body</body></html>",
    )
    .unwrap();
    std::fs::write(outside.join("keep.txt"), b"outside keep").unwrap();
    for index in 0..10 {
        let dir = outside.join(format!("run-preexisting-{index:02}"));
        std::fs::create_dir_all(&dir).unwrap();
        std::fs::write(dir.join("data.txt"), b"outside run data").unwrap();
    }
    let evidence_root = workspace.join(".dsh-delivery-evidence");
    k32_make_dir_link(&evidence_root, &outside);
    let outside_before = k32_snapshot_tree(&outside);

    let provider = Arc::new(ReviewInputRoute::new(
        vec![
            routed_turn(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 0,
                    tool_name: "fs.write".into(),
                    arguments: json!({
                        "path": pet_kernel::paths::display_path(&html),
                        "content": "<!doctype html><html><body>changed body</body></html>",
                    }),
                }],
            ),
            route_text("draft"),
        ],
        CLEAN_REPORT,
    ));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.workflow = ApprovalPolicy::Allow;
    config.task_children = 2;
    config.loop_config.mode = PermissionMode::Interactive;
    config.loop_config.interactive = true;
    config.loop_config.ui_available = true;
    config.loop_config.turn_checkpoints = false;
    config.loop_config.budget.max_model_requests = Some(32);
    let harness = Arc::new(
        Harness::open(config)
            .unwrap()
            .with_provider(provider.clone()),
    );
    harness
        .store()
        .config_patch(pet_store::ConfigPatchRequest {
            namespace: ConfigService::CONNECTIONS.into(),
            expected_revision: None,
            document: json!({"fishSchool":{"enabled":true}}),
            fingerprint: json!({"test":"junction-e2e"}),
            mutation_id: "mutation:school:junction-e2e".into(),
            activation: pet_store::Activation::Applied,
        })
        .unwrap();

    let report = k32_run_turn(&harness, "junction-e2e", 0).await;
    let outside_after = k32_snapshot_tree(&outside);
    assert_eq!(
        outside_before, outside_after,
        "evidence root junction target must not be written to or pruned"
    );

    let inputs = k32_last_reviewer_inputs(&provider).expect("reviewer still spawned");
    let baseline = &inputs["originalBaseline"][0];
    assert_eq!(baseline["state"], json!("captured"), "{baseline}");
    assert!(baseline["baselinePath"].is_null(), "{baseline}");
    assert!(
        baseline["unavailableReason"]
            .as_str()
            .is_some_and(|reason| !reason.is_empty()),
        "captured baseline needs explicit unavailableReason: {baseline}"
    );
    assert_eq!(
        inputs["independentDeliveryEvidence"]["reasonCode"],
        json!("evidence_root_unavailable"),
        "probe must report evidence unavailable instead of writing through link: {}",
        inputs["independentDeliveryEvidence"]
    );
    assert!(inputs["changedPaths"].is_array() && inputs["userGoal"].is_string());
    let reviewers = k32_auto_reviewer_allowed_paths(&harness, &report.turn_id);
    assert_eq!(reviewers.len(), 1);
    assert!(
        reviewers[0]
            .iter()
            .all(|allowed| !allowed.contains(".dsh-delivery-evidence")),
        "unsafe evidence dir must not be added to allowed_paths: {:?}",
        reviewers[0]
    );

    k32_unlink_dir_link(&evidence_root);
    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn k32_narrow_parent_scope_keeps_review_when_baseline_dir_unreadable() {
    let root = std::env::temp_dir().join(format!(
        "fish-review-k32-narrow-scope-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let workspace = root.join("workspace");
    let sub = workspace.join("sub");
    std::fs::create_dir_all(&sub).unwrap();
    let note = sub.join("notes.md");
    std::fs::write(&note, "sub original").unwrap();

    let provider = Arc::new(ReviewInputRoute::new(
        vec![
            routed_turn(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 0,
                    tool_name: "fs.write".into(),
                    arguments: json!({
                        "path": pet_kernel::paths::display_path(&note),
                        "content": "sub updated",
                    }),
                }],
            ),
            route_text("draft"),
        ],
        CLEAN_REPORT,
    ));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.workflow = ApprovalPolicy::Allow;
    config.task_children = 2;
    config.loop_config.mode = PermissionMode::Interactive;
    config.loop_config.interactive = true;
    config.loop_config.ui_available = true;
    config.loop_config.turn_checkpoints = false;
    config.loop_config.budget.max_model_requests = Some(32);
    let sub_root_display = pet_kernel::paths::display_path(&sub);
    config.policy.parent_scope_roots = vec![sub_root_display.clone()];
    let harness = Arc::new(
        Harness::open(config)
            .unwrap()
            .with_provider(provider.clone()),
    );
    harness
        .store()
        .config_patch(pet_store::ConfigPatchRequest {
            namespace: ConfigService::CONNECTIONS.into(),
            expected_revision: None,
            document: json!({"fishSchool":{"enabled":true}}),
            fingerprint: json!({"test":"narrow-scope"}),
            mutation_id: "mutation:school:narrow-scope".into(),
            activation: pet_store::Activation::Applied,
        })
        .unwrap();

    let report = k32_run_turn(&harness, "narrow-scope", 0).await;
    let inputs = k32_last_reviewer_inputs(&provider)
        .expect("reviewer spawn must not fail solely because baseline dir is outside parent scope");
    let baseline = &inputs["originalBaseline"][0];
    assert_eq!(baseline["state"], json!("captured"), "{baseline}");
    assert!(baseline["baselinePath"].is_null(), "{baseline}");
    assert!(
        baseline["unavailableReason"]
            .as_str()
            .is_some_and(|reason| !reason.is_empty()),
        "captured baseline must explain unavailable copy under narrow scope: {baseline}"
    );
    assert!(inputs["changedPaths"].is_array() && inputs["userGoal"].is_string());

    let reviewers = k32_auto_reviewer_allowed_paths(&harness, &report.turn_id);
    assert_eq!(reviewers.len(), 1, "auto reviewer child row must exist");
    for allowed in &reviewers[0] {
        assert!(
            !allowed.contains(".dsh-delivery-evidence"),
            "unreadable evidence dir must not be added to allowed_paths: {:?}",
            reviewers[0]
        );
        assert!(
            allowed.trim_end_matches(['/', '\\']) == sub_root_display.trim_end_matches(['/', '\\'])
                || allowed.starts_with(&format!("{sub_root_display}/")),
            "allowed_paths entry must stay inside parent scope: {allowed}"
        );
    }

    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// Loop follow-up: delivery_paths probe discovery, overflow totals, BaselineState::Unavailable,
// and bounded rerun/freshness reviewer instructions.
// ---------------------------------------------------------------------------

fn k32_full_reviewer_prompt(provider: &ReviewInputRoute) -> String {
    provider
        .requests()
        .into_iter()
        .rev()
        .find(|request| {
            request
                .messages
                .iter()
                .any(|message| message.text.contains(REVIEW_BRIEF))
        })
        .map(|request| {
            request
                .messages
                .iter()
                .map(|message| message.text.as_str())
                .collect::<Vec<_>>()
                .join("\n")
        })
        .expect("automatic reviewer request sent")
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn k32_probe_uses_delivery_paths_for_seventeenth_html_beyond_display_bound() {
    let root = std::env::temp_dir().join(format!(
        "fish-review-k32-17html-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();
    let html = workspace.join("index.html");
    std::fs::write(&html, "<!doctype html><html><body>v0</body></html>").unwrap();

    let mut calls = Vec::new();
    for index in 0..16u32 {
        let file = workspace.join(format!("bulk-{index:02}.txt"));
        calls.push(ToolCallDraft {
            call_index: index,
            tool_name: "fs.write".into(),
            arguments: json!({
                "path": pet_kernel::paths::display_path(&file),
                "content": format!("text file {index}"),
            }),
        });
    }
    calls.push(ToolCallDraft {
        call_index: 16,
        tool_name: "fs.write".into(),
        arguments: json!({
            "path": pet_kernel::paths::display_path(&html),
            "content": "<!doctype html><html><body>v1 updated html</body></html>",
        }),
    });

    let (harness, provider) = k32_open_harness_for_workspace(
        "seventeenth-html",
        &workspace,
        &root.join("store"),
        vec![
            routed_turn(FinishReason::ToolUse, "", calls),
            route_text("draft"),
        ],
        |config| {
            config.loop_config.budget.max_wall_clock_ms = 200_000;
            config.loop_config.wall_clock_explicit = true;
        },
    )
    .await;

    k32_run_turn(&harness, "seventeenth-html", 0).await;
    let inputs = k32_last_reviewer_inputs(&provider).expect("reviewer inputs present");
    assert_eq!(
        inputs["changedPaths"].as_array().map(Vec::len),
        Some(16),
        "changedPaths display stays bounded at 16: {}",
        inputs["changedPaths"]
    );
    assert_eq!(inputs["changedPathsTotal"], json!(17), "{inputs}");
    assert_eq!(inputs["changedPathsDropped"], json!(1), "{inputs}");
    assert_eq!(
        inputs["overflow"]["changedPaths"],
        json!(true),
        "explicit overflow must flag omitted changedPaths: {inputs}"
    );
    assert_eq!(
        inputs["independentDeliveryEvidence"]["applies"],
        json!(true),
        "17th changed HTML in delivery_paths must still select web deliverable for probe: {}",
        inputs["independentDeliveryEvidence"]
    );
    assert_eq!(
        inputs["independentDeliveryEvidence"]["reasonCode"],
        json!("insufficient_review_budget"),
        "probe candidate should be the HTML deliverable (skipped by budget here, not not_applicable)"
    );
    let prompt = k32_full_reviewer_prompt(&provider);
    assert!(
        prompt.contains("changedPathsTotal") && prompt.contains("overflow"),
        "reviewer brief must explain bounded changedPaths and overflow"
    );

    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn k32_inputs_carry_observation_totals_overflow_and_post_exec_change_flag() {
    let root = std::env::temp_dir().join(format!(
        "fish-review-k32-obs-overflow-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();
    let note = workspace.join("notes.md");

    let mut calls = Vec::new();
    for index in 0..20u32 {
        let arguments = if cfg!(windows) {
            json!({"program":"cmd","args":["/c","echo",format!("k32-obs-{index}")]})
        } else {
            json!({"program":"sh","args":["-c",format!("echo k32-obs-{index}")]})
        };
        calls.push(ToolCallDraft {
            call_index: index,
            tool_name: "exec.run".into(),
            arguments,
        });
    }
    calls.push(ToolCallDraft {
        call_index: 20,
        tool_name: "fs.write".into(),
        arguments: json!({
            "path": pet_kernel::paths::display_path(&note),
            "content": "written after the last recorded exec.run",
        }),
    });

    let (harness, provider) = k32_open_harness_for_workspace(
        "obs-overflow",
        &workspace,
        &root.join("store"),
        vec![
            routed_turn(FinishReason::ToolUse, "", calls),
            route_text("draft"),
        ],
        |_| {},
    )
    .await;

    k32_run_turn(&harness, "obs-overflow", 0).await;
    let inputs = k32_last_reviewer_inputs(&provider).expect("reviewer inputs present");
    assert_eq!(
        inputs["hostObservations"].as_array().map(Vec::len),
        Some(16),
        "hostObservations stays bounded at 16: {}",
        inputs["hostObservations"]
    );
    assert_eq!(inputs["hostObservationsTotal"], json!(20), "{inputs}");
    assert_eq!(inputs["hostObservationsDropped"], json!(4), "{inputs}");
    assert_eq!(
        inputs["overflow"]["hostObservations"],
        json!(true),
        "{inputs}"
    );
    assert_eq!(
        inputs["workspaceChangedAfterLastExecution"],
        json!(true),
        "fs.write after exec.run must set workspaceChangedAfterLastExecution=true: {inputs}"
    );

    let prompt = k32_full_reviewer_prompt(&provider);
    assert!(
        !prompt.contains("或要求父回合补跑同一命令"),
        "prompt must not blanket-forbid rerunning the same command"
    );
    assert!(
        prompt.contains("不得写成“未执行”") && prompt.contains("不得把已执行说成未执行"),
        "prompt may only forbid reporting executed commands as unexecuted"
    );
    assert!(
        prompt.contains("workspaceChangedAfterLastExecution=true")
            && prompt.contains("复验")
            && prompt.contains("nextCheck"),
        "prompt must allow nextCheck re-verification on failure/interruption/post-exec change"
    );
    assert!(
        prompt.contains("hostObservationsDropped") && prompt.contains("未展示不等于"),
        "prompt must explain overflow fields and that omitted items do not mean nonexistent"
    );

    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn k32_baseline_unavailable_for_command_then_direct_write_never_captures_intermediate() {
    let root = std::env::temp_dir().join(format!(
        "fish-review-k32-unavail-e2e-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();
    let note = workspace.join("notes.md");
    std::fs::write(&note, "original-before-command").unwrap();

    let script = vec![
        routed_turn(
            FinishReason::ToolUse,
            "",
            vec![ToolCallDraft {
                call_index: 0,
                tool_name: "exec.run".into(),
                arguments: json!({
                    "program":"python",
                    "args":["-c","import pathlib,sys; pathlib.Path(sys.argv[1]).write_text(sys.argv[2], encoding='utf-8')", pet_kernel::paths::display_path(&note), "intermediate-from-command"]
                }),
            }],
        ),
        routed_turn(
            FinishReason::ToolUse,
            "",
            vec![ToolCallDraft {
                call_index: 1,
                tool_name: "fs.write".into(),
                arguments: json!({
                    "path": pet_kernel::paths::display_path(&note),
                    "content": "later-direct-write",
                }),
            }],
        ),
        route_text("draft"),
    ];
    let (harness, provider) = k32_open_harness_for_workspace(
        "unavail-e2e",
        &workspace,
        &root.join("store"),
        script,
        |_| {},
    )
    .await;

    k32_run_turn(&harness, "unavail-e2e", 0).await;
    let inputs = k32_last_reviewer_inputs(&provider).expect("reviewer inputs present");
    let baselines = inputs["originalBaseline"]
        .as_array()
        .expect("originalBaseline array present");
    let item = baselines
        .iter()
        .find(|item| {
            item["path"]
                .as_str()
                .is_some_and(|path| path.ends_with("notes.md"))
        })
        .unwrap_or_else(|| panic!("notes.md baseline entry missing: {inputs}"));
    assert_eq!(item["state"], json!("unavailable"), "{item}");
    assert!(item["baselinePath"].is_null(), "{item}");
    assert!(
        item["unavailableReason"]
            .as_str()
            .is_some_and(|reason| !reason.is_empty()),
        "unavailable baseline must carry unavailableReason: {item}"
    );
    assert_eq!(
        inputs["originalBaselinesTotal"],
        json!(baselines.len()),
        "originalBaselinesTotal must count recorded path baselines: {inputs}"
    );
    assert!(inputs["originalBaselinesDropped"].is_u64(), "{inputs}");
    assert!(
        inputs["overflow"]["originalBaselines"].is_boolean(),
        "{inputs}"
    );

    for file in recursive_files(&workspace.join(".dsh-delivery-evidence")) {
        if let Ok(text) = std::fs::read_to_string(&file) {
            assert!(
                !text.contains("intermediate-from-command") && !text.contains("later-direct-write"),
                "intermediate drafts must never be written as original baseline copies: {file:?}"
            );
        }
    }
    let prompt = k32_full_reviewer_prompt(&provider);
    assert!(
        prompt.contains("state=unavailable") && prompt.contains("unavailableReason"),
        "prompt must explain state=unavailable and unavailableReason"
    );

    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn k32_capacity_overflow_marks_excess_baselines_unavailable_with_metadata() {
    let root = std::env::temp_dir().join(format!(
        "fish-review-k32-baseline-overflow-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();

    let mut calls = Vec::new();
    for index in 0..18u32 {
        let file = workspace.join(format!("item-{index:02}.md"));
        std::fs::write(&file, format!("original {index}")).unwrap();
        calls.push(ToolCallDraft {
            call_index: index,
            tool_name: "fs.write".into(),
            arguments: json!({
                "path": pet_kernel::paths::display_path(&file),
                "content": format!("updated {index}"),
            }),
        });
    }

    let (harness, provider) = k32_open_harness_for_workspace(
        "baseline-overflow",
        &workspace,
        &root.join("store"),
        vec![
            routed_turn(FinishReason::ToolUse, "", calls),
            route_text("draft"),
        ],
        |_| {},
    )
    .await;

    k32_run_turn(&harness, "baseline-overflow", 0).await;
    let inputs = k32_last_reviewer_inputs(&provider).expect("reviewer inputs present");
    assert_eq!(inputs["originalBaselinesTotal"], json!(18), "{inputs}");
    assert_eq!(inputs["originalBaselinesDropped"], json!(2), "{inputs}");
    assert_eq!(
        inputs["overflow"]["originalBaselines"],
        json!(true),
        "{inputs}"
    );
    let baselines = inputs["originalBaseline"]
        .as_array()
        .expect("originalBaseline array present");
    assert_eq!(
        baselines.len(),
        18,
        "over-capacity paths must remain as metadata entries, never silently vanish: {inputs}"
    );
    for item in &baselines[16..] {
        assert_eq!(item["state"], json!("unavailable"), "{item}");
        assert!(item["baselinePath"].is_null(), "{item}");
        assert!(
            item["unavailableReason"]
                .as_str()
                .is_some_and(|reason| !reason.is_empty()),
            "content-dropped baseline must state unavailableReason: {item}"
        );
    }

    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// Final-review follow-up: P2-1 probe consumption lifetime, P2-2 first-round narrow scope,
// P1-3 bounded baseline metadata display.
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn k32_narrow_scope_first_turn_never_writes_baseline_copy_before_readability_check() {
    let root = std::env::temp_dir().join(format!(
        "fish-review-k32-narrow-first-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let workspace = root.join("workspace");
    let sub = workspace.join("sub");
    std::fs::create_dir_all(&sub).unwrap();
    let note = sub.join("notes.md");
    std::fs::write(&note, "round-zero").unwrap();

    let mut script = Vec::new();
    for round in 0..2u32 {
        script.push(routed_turn(
            FinishReason::ToolUse,
            "",
            vec![ToolCallDraft {
                call_index: round,
                tool_name: "fs.write".into(),
                arguments: json!({
                    "path": pet_kernel::paths::display_path(&note),
                    "content": format!("round-{round}"),
                }),
            }],
        ));
        script.push(route_text("draft"));
    }

    let (harness, provider) = k32_open_harness_for_workspace(
        "narrow-first",
        &workspace,
        &root.join("store"),
        script,
        |config| {
            config.policy.parent_scope_roots = vec![pet_kernel::paths::display_path(&sub)];
        },
    )
    .await;

    let evidence_root = workspace.join(".dsh-delivery-evidence");
    assert!(
        !evidence_root.exists(),
        "fixture requires fresh evidence root"
    );

    for turn_index in 0..2 {
        let report = k32_run_turn(&harness, "narrow-first", turn_index).await;
        assert!(!k32_auto_reviewer_allowed_paths(&harness, &report.turn_id).is_empty());
        let inputs = k32_last_reviewer_inputs(&provider).expect("reviewer inputs present");
        let item = &inputs["originalBaseline"][0];
        assert_eq!(
            item["state"],
            json!("captured"),
            "round {turn_index}: {item}"
        );
        assert!(item["baselinePath"].is_null(), "round {turn_index}: {item}");
        assert!(
            item["unavailableReason"]
                .as_str()
                .is_some_and(|reason| !reason.is_empty()),
            "round {turn_index}: {item}"
        );
        let files = recursive_files(&evidence_root);
        assert!(
            files.is_empty(),
            "round {turn_index}: narrow-scope baseline must not write files to sub sibling: {files:?}"
        );
        assert!(
            k32_run_dirs(&evidence_root).into_iter().all(|dir| !dir
                .file_name()
                .and_then(|n| n.to_str())
                .unwrap_or("")
                .starts_with("review-baseline-")),
            "round {turn_index}: no baseline run dir may be materialized outside readable scope"
        );
    }

    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn k32_unavailable_baselines_capped_with_totals_and_small_json() {
    let count = 120usize;
    let root = std::env::temp_dir().join(format!(
        "fish-review-k32-unavail-cap-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let workspace = root.join("workspace");
    let assets = workspace.join("build").join("assets");
    std::fs::create_dir_all(&assets).unwrap();
    for index in 0..count {
        std::fs::write(assets.join(format!("chunk-{index:04}.txt")), b"a").unwrap();
    }

    let py_args =
        "import pathlib,sys; d=pathlib.Path(sys.argv[1]); [ (d / ('chunk-%04d.txt' % i)).write_text('b') for i in range(120) ]";
    let script = vec![
        routed_turn(
            FinishReason::ToolUse,
            "",
            vec![ToolCallDraft {
                call_index: 0,
                tool_name: "exec.run".into(),
                arguments: json!({
                    "program": "python",
                    "args": ["-c", py_args, pet_kernel::paths::display_path(&assets)],
                }),
            }],
        ),
        route_text("draft"),
    ];
    let (harness, provider) = k32_open_harness_for_workspace(
        "unavail-cap",
        &workspace,
        &root.join("store"),
        script,
        |_| {},
    )
    .await;

    k32_run_turn(&harness, "unavail-cap", 0).await;
    let inputs = k32_last_reviewer_inputs(&provider).expect("reviewer inputs present");
    let baselines = inputs["originalBaseline"]
        .as_array()
        .expect("originalBaseline displayed array");
    assert!(
        baselines.len() <= 32,
        "baseline display must be bounded to <=32 entries, got {} (total len={})",
        baselines.len(),
        inputs["originalBaselinesTotal"]
    );
    assert_eq!(
        inputs["originalBaselinesTotal"],
        json!(count),
        "full total preserved"
    );
    assert!(
        inputs["originalBaselinesDropped"].as_u64().unwrap_or(0) >= (count - 32) as u64,
        "unshown entries must be reflected in dropped count: {inputs}"
    );
    assert_eq!(inputs["overflow"]["originalBaselines"], json!(true));
    let serialized_len = serde_json::to_string(&inputs).unwrap().len();
    assert!(
        serialized_len < 200_000,
        "reviewer inputs JSON must stay under 200,000 chars, got {serialized_len}"
    );
    let prompt = k32_full_reviewer_prompt(&provider);
    assert!(
        prompt.contains("未展示不等于") && prompt.contains("32"),
        "prompt must state baseline display cap and unshown-does-not-mean-absent"
    );

    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

struct GatedScreenshotReviewerProvider {
    limits: ModelLimits,
    parent: Mutex<VecDeque<ProviderOutcome>>,
    started_tx: Mutex<Option<tokio::sync::oneshot::Sender<String>>>,
    release_rx: Mutex<Option<tokio::sync::oneshot::Receiver<()>>>,
    review_step: std::sync::atomic::AtomicUsize,
    saw_image: AtomicBool,
}

impl Provider for GatedScreenshotReviewerProvider {
    fn provider_id(&self) -> &str {
        "provider:gated-screenshot-reviewer"
    }
    fn default_model_id(&self) -> &str {
        "model:gated-screenshot-reviewer"
    }
    fn model_limits(&self) -> Option<ModelLimits> {
        Some(self.limits)
    }
    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        Some(ModelCapabilities::declared(
            self.limits,
            CapabilityState::Supported,
            CapabilityState::Supported,
            CapabilityState::Unknown,
        ))
    }
    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        let joined = request
            .messages
            .iter()
            .map(|message| message.text.as_str())
            .collect::<Vec<_>>()
            .join("\n");
        Box::pin(async move {
            let outcome = if joined.contains(REVIEW_BRIEF) {
                let step = self.review_step.fetch_add(1, Ordering::SeqCst);
                if step == 0 {
                    let screenshot = k32_inputs_from_text(&joined)
                        .and_then(|v| {
                            v["independentDeliveryEvidence"]["defaultScreenshot"]
                                .as_str()
                                .map(str::to_string)
                        })
                        .unwrap_or_default();
                    if let Some(tx) = self.started_tx.lock().unwrap().take() {
                        let _ = tx.send(screenshot.clone());
                    }
                    let release = self.release_rx.lock().unwrap().take();
                    if let Some(rx) = release {
                        let _ = rx.await;
                    }
                    routed_turn(
                        FinishReason::ToolUse,
                        "",
                        vec![ToolCallDraft {
                            call_index: 0,
                            tool_name: "fs.read".into(),
                            arguments: json!({"path": screenshot}),
                        }],
                    )
                } else {
                    if request.messages.iter().any(|m| !m.images.is_empty()) {
                        self.saw_image.store(true, Ordering::SeqCst);
                    }
                    route_text(CLEAN_REPORT)
                }
            } else {
                self.parent
                    .lock()
                    .unwrap()
                    .pop_front()
                    .unwrap_or_else(|| route_text("final"))
            };
            if !outcome.text.is_empty() {
                sink.on_text(&outcome.text);
            }
            for call in &outcome.tool_calls {
                sink.on_tool_call(call.clone());
            }
            sink.on_usage(outcome.usage.clone());
            Ok(outcome)
        })
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 6)]
async fn k32_probe_screenshot_remains_active_and_readable_until_reviewer_finishes() {
    let root = std::env::temp_dir().join(format!(
        "fish-review-k32-probe-life-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();
    let html = workspace.join("index.html");
    std::fs::write(
        &html,
        "<!doctype html><html><body><h1>before</h1></body></html>",
    )
    .unwrap();
    std::fs::write(workspace.join("other.txt"), b"note-0").unwrap();

    let (started_tx, started_rx) = tokio::sync::oneshot::channel();
    let (release_tx, release_rx) = tokio::sync::oneshot::channel();
    let provider_a = Arc::new(GatedScreenshotReviewerProvider {
        limits: ModelLimits::declared(131_072, 8_192).unwrap(),
        parent: Mutex::new(VecDeque::from([
            routed_turn(
                FinishReason::ToolUse,
                "",
                vec![ToolCallDraft {
                    call_index: 0,
                    tool_name: "fs.write".into(),
                    arguments: json!({
                        "path": pet_kernel::paths::display_path(&html),
                        "content": "<!doctype html><html><body><h1>after</h1></body></html>",
                    }),
                }],
            ),
            route_text("draft"),
        ])),
        started_tx: Mutex::new(Some(started_tx)),
        release_rx: Mutex::new(Some(release_rx)),
        review_step: std::sync::atomic::AtomicUsize::new(0),
        saw_image: AtomicBool::new(false),
    });

    let mut config_a = HarnessConfig::new(root.join("store-a"), &workspace);
    config_a.workflow = ApprovalPolicy::Allow;
    config_a.task_children = 2;
    config_a.loop_config.mode = PermissionMode::Interactive;
    config_a.loop_config.interactive = true;
    config_a.loop_config.ui_available = true;
    config_a.loop_config.turn_checkpoints = false;
    config_a.loop_config.budget.max_model_requests = Some(32);
    let harness_a = Arc::new(
        Harness::open(config_a)
            .unwrap()
            .with_provider(provider_a.clone() as Arc<dyn Provider>),
    );
    harness_a
        .store()
        .config_patch(pet_store::ConfigPatchRequest {
            namespace: ConfigService::CONNECTIONS.into(),
            expected_revision: None,
            document: json!({"fishSchool":{"enabled":true}}),
            fingerprint: json!({"test":"probe-life-a"}),
            mutation_id: "mutation:school:probe-life-a".into(),
            activation: pet_store::Activation::Applied,
        })
        .unwrap();

    seed_model_delegation(
        harness_a.store(),
        &harness_a.instance_identity().session_id,
        "turn:probe-life-a",
    );
    let harness_for_turn = harness_a.clone();
    let turn_a = tokio::spawn(async move {
        tokio::time::timeout(
            Duration::from_secs(240),
            harness_for_turn.run_once(
                harness_for_turn
                    .instance_identity()
                    .with_turn("turn:probe-life-a"),
                "submission:probe-life-a",
                &json!({"text":"update the html page"}),
                TurnControl {
                    cancel: CancelToken::new(),
                    display: Arc::new(NullDisplay),
                    approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                    steering: Arc::new(SharedSteering::new()),
                },
            ),
        )
        .await
    });

    let screenshot = tokio::time::timeout(Duration::from_secs(180), started_rx)
        .await
        .expect("reviewer request reached before deadline")
        .expect("started signal sent");
    assert!(
        Path::new(&screenshot).is_file(),
        "probe must have produced a real defaultScreenshot at {screenshot}"
    );

    // Another session in the same workspace finishes 9 pure-text baseline runs (> keep 8).
    let other = workspace.join("other.txt");
    let mut churn_script = Vec::new();
    for index in 0..9 {
        churn_script.push(routed_turn(
            FinishReason::ToolUse,
            "",
            vec![ToolCallDraft {
                call_index: index,
                tool_name: "fs.write".into(),
                arguments: json!({
                    "path": pet_kernel::paths::display_path(&other),
                    "content": format!("note-{index}"),
                }),
            }],
        ));
        churn_script.push(route_text("draft"));
    }
    let (harness_b, _provider_b) = k32_open_harness_for_workspace(
        "probe-life-churn",
        &workspace,
        &root.join("store-b"),
        churn_script,
        |_| {},
    )
    .await;
    for index in 0..9 {
        k32_run_turn(&harness_b, "probe-life-churn", index).await;
    }

    assert!(
        Path::new(&screenshot).is_file(),
        "A's defaultScreenshot must survive other sessions' pruning while A's reviewer is still running"
    );
    let probe_dir = Path::new(&screenshot)
        .ancestors()
        .find(|dir| {
            dir.parent().is_some_and(|p| {
                p.file_name().and_then(|n| n.to_str()) == Some(".dsh-delivery-evidence")
            })
        })
        .expect("screenshot under probe run dir")
        .to_path_buf();
    assert_eq!(
        k32_marker_state(&probe_dir).as_deref(),
        Some("active"),
        "probe run dir must stay marked active throughout reviewer consumption"
    );

    let _ = release_tx.send(());
    let report_a = turn_a
        .await
        .expect("A task joins")
        .expect("A turn finishes within 240s")
        .expect("A turn runs");
    drop(harness_b);
    assert!(
        provider_a.saw_image.load(Ordering::SeqCst),
        "reviewer must actually fs.read the original screenshot image after concurrent reviews"
    );
    assert_eq!(
        k32_marker_state(&probe_dir).as_deref(),
        Some("finished"),
        "probe run dir becomes finished once review exits so normal pruning can recycle it"
    );

    drop(harness_a);
    let _ = report_a;
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// The automatic reviewer is the fallback for a turn that did not already await a
// model-spawned reviewer on the current candidate. A committed reviewer-role child that
// was spawned after the last candidate change and whose result the model fetched with a
// its committed result was confirmed in the model's context covers that candidate; a
// reviewer that predates a later edit or plan check change, a path-narrowed local reviewer,
// or a reviewer whose result the model was never shown leaves the review due.
// ---------------------------------------------------------------------------

struct AwaitingReviewer {
    limits: ModelLimits,
    workspace: PathBuf,
    edit_after_wait: bool,
    step: Mutex<usize>,
    requests: Mutex<Vec<ProviderRequest>>,
}

impl AwaitingReviewer {
    fn new(workspace: &Path, edit_after_wait: bool) -> Self {
        Self {
            limits: ModelLimits::declared(131_072, 8_192).expect("limits"),
            workspace: workspace.to_path_buf(),
            edit_after_wait,
            step: Mutex::new(0),
            requests: Mutex::new(Vec::new()),
        }
    }

    fn requests(&self) -> Vec<ProviderRequest> {
        self.requests.lock().expect("requests").clone()
    }

    fn review_requests(&self) -> usize {
        self.requests()
            .iter()
            .filter(|request| {
                request
                    .messages
                    .iter()
                    .any(|message| message.text.contains("独立挑刺"))
            })
            .count()
    }
}

fn task_id_from_request(request: &ProviderRequest) -> Option<String> {
    let mut joined = String::new();
    for message in &request.messages {
        joined.push_str(&message.text);
        joined.push('\n');
    }
    let after_key = joined.split("\"taskId\"").nth(1)?;
    let after_prefix = after_key.split("task:").nth(1)?;
    let end = after_prefix.find('"')?;
    Some(format!("task:{}", &after_prefix[..end]))
}

impl Provider for AwaitingReviewer {
    fn provider_id(&self) -> &str {
        "provider:awaiting-review"
    }
    fn default_model_id(&self) -> &str {
        "model:awaiting-review"
    }
    fn model_limits(&self) -> Option<ModelLimits> {
        Some(self.limits)
    }
    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        Some(ModelCapabilities::declared(
            self.limits,
            CapabilityState::Unsupported,
            CapabilityState::Supported,
            CapabilityState::Unknown,
        ))
    }
    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            self.requests
                .lock()
                .expect("requests")
                .push(request.clone());
            let review = request
                .messages
                .iter()
                .any(|message| message.text.contains("独立挑刺"));
            let child = request
                .messages
                .iter()
                .any(|message| message.text.contains("You are the Reviewer role"));
            let checkpoint = request
                .messages
                .iter()
                .any(|message| message.text.contains("Act as the turn's stop checkpoint"));
            let outcome = if review {
                route_text("review: no material gap")
            } else if child {
                route_text("reviewed the note; no material gap found")
            } else if checkpoint {
                route_text(r#"{"status":"done","reason":"complete"}"#)
            } else {
                let step = {
                    let mut step = self.step.lock().expect("step");
                    let current = *step;
                    *step += 1;
                    current
                };
                match step {
                    0 => write_turn(&self.workspace, "first", 0),
                    1 => ProviderOutcome {
                        finish_reason: FinishReason::ToolUse,
                        usage: Usage::reported(10, 5),
                        text: String::new(),
                        reasoning: String::new(),
                        tool_calls: vec![ToolCallDraft {
                            call_index: 1,
                            tool_name: "task.spawn".into(),
                            arguments: json!({
                                "task": "review the note for gaps",
                                "roleId": "reviewer",
                                "workspaceMode": "read_only",
                            }),
                        }],
                        attempts: 1,
                    },
                    2 => ProviderOutcome {
                        finish_reason: FinishReason::ToolUse,
                        usage: Usage::reported(10, 5),
                        text: String::new(),
                        reasoning: String::new(),
                        tool_calls: vec![ToolCallDraft {
                            call_index: 2,
                            tool_name: "wait".into(),
                            arguments: json!({
                                "taskId": task_id_from_request(&request)
                                    .expect("spawned task id in the parent context"),
                                "timeoutMs": 30_000,
                            }),
                        }],
                        attempts: 1,
                    },
                    3 if self.edit_after_wait => write_turn(&self.workspace, "second", 3),
                    _ => route_text("final"),
                }
            };
            if !outcome.text.is_empty() {
                sink.on_text(&outcome.text);
            }
            for call in &outcome.tool_calls {
                sink.on_tool_call(call.clone());
            }
            sink.on_usage(outcome.usage.clone());
            Ok(outcome)
        })
    }
}

async fn awaiting_reviewer_case(
    label: &str,
    edit_after_wait: bool,
) -> (
    pet_loop::TurnReport,
    Arc<Harness>,
    Arc<AwaitingReviewer>,
    PathBuf,
) {
    let root = std::env::temp_dir().join(format!(
        "fish-auto-review-await-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();
    let provider = Arc::new(AwaitingReviewer::new(&workspace, edit_after_wait));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.workflow = ApprovalPolicy::Allow;
    config.task_children = 2;
    config.loop_config.mode = PermissionMode::Interactive;
    config.loop_config.interactive = true;
    config.loop_config.ui_available = true;
    config.loop_config.turn_checkpoints = false;
    let harness = Arc::new(
        Harness::open(config)
            .unwrap()
            .with_provider(provider.clone()),
    );
    harness
        .store()
        .config_patch(pet_store::ConfigPatchRequest {
            namespace: ConfigService::CONNECTIONS.into(),
            expected_revision: None,
            document: json!({"fishSchool":{"enabled":true}}),
            fingerprint: json!({"test":label}),
            mutation_id: "mutation:school".into(),
            activation: pet_store::Activation::Applied,
        })
        .unwrap();
    let report = run_turn(
        &harness,
        "turn:await-reviewer",
        &format!("submission:{label}"),
        "write a note",
    )
    .await;
    (report, harness, provider, root)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_awaited_committed_reviewer_child_covers_the_current_candidate() {
    let (report, harness, provider, root) = awaiting_reviewer_case("covers", false).await;
    assert_eq!(report.answer, "final", "{:?}", report.reason_codes);
    let children = harness
        .store()
        .task_children("turn:await-reviewer")
        .unwrap();
    let reviewer = children
        .iter()
        .find(|child| {
            child.origin.as_deref() == Some("model_task_spawn")
                && child.role_id.as_deref() == Some("reviewer")
        })
        .unwrap_or_else(|| panic!("the model-spawned reviewer child is recorded: {children:?}"));
    assert_eq!(reviewer.state, "settled");
    assert!(
        children
            .iter()
            .all(|child| child.origin.as_deref() != Some("auto_reviewer")),
        "the automatic reviewer must not repeat a review the model awaited on the same candidate: {children:?}"
    );
    assert_eq!(
        provider.review_requests(),
        0,
        "no automatic review request is sent for a candidate the model already awaited a reviewer on"
    );
    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_reviewer_child_ahead_of_a_later_edit_does_not_cover_the_changed_candidate() {
    let (report, harness, provider, root) = awaiting_reviewer_case("stale", true).await;
    assert_eq!(report.answer, "final", "{:?}", report.reason_codes);
    assert_eq!(
        provider.review_requests(),
        1,
        "a workspace edit after the reviewer child settled makes the automatic reviewer due again"
    );
    let children = harness
        .store()
        .task_children("turn:await-reviewer")
        .unwrap();
    assert!(
        children
            .iter()
            .any(|child| child.origin.as_deref() == Some("auto_reviewer")),
        "the automatic reviewer runs for the changed candidate: {children:?}"
    );
    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum ReviewerCoverageFlow {
    UnkeyedSelector,
    NarrowedAllowedPaths,
    DeliveryCheckAfterReviewer,
}

struct FlowReviewer {
    limits: ModelLimits,
    workspace: PathBuf,
    mode: ReviewerCoverageFlow,
    step: Mutex<usize>,
    requests: Mutex<Vec<ProviderRequest>>,
}

impl FlowReviewer {
    fn new(workspace: &Path, mode: ReviewerCoverageFlow) -> Self {
        Self {
            limits: ModelLimits::declared(131_072, 8_192).expect("limits"),
            workspace: workspace.to_path_buf(),
            mode,
            step: Mutex::new(0),
            requests: Mutex::new(Vec::new()),
        }
    }

    fn review_requests(&self) -> usize {
        self.requests
            .lock()
            .expect("requests")
            .iter()
            .filter(|request| {
                request
                    .messages
                    .iter()
                    .any(|message| message.text.contains("独立挑刺"))
            })
            .count()
    }
}

impl Provider for FlowReviewer {
    fn provider_id(&self) -> &str {
        "provider:coverage-flow"
    }
    fn default_model_id(&self) -> &str {
        "model:coverage-flow"
    }
    fn model_limits(&self) -> Option<ModelLimits> {
        Some(self.limits)
    }
    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        Some(ModelCapabilities::declared(
            self.limits,
            CapabilityState::Unsupported,
            CapabilityState::Supported,
            CapabilityState::Unknown,
        ))
    }
    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            self.requests
                .lock()
                .expect("requests")
                .push(request.clone());
            let review = request
                .messages
                .iter()
                .any(|message| message.text.contains("独立挑刺"));
            let child = request
                .messages
                .iter()
                .any(|message| message.text.contains("You are the Reviewer role"));
            let checkpoint = request
                .messages
                .iter()
                .any(|message| message.text.contains("Act as the turn's stop checkpoint"));
            let outcome = if review {
                route_text("review: no material gap")
            } else if child {
                route_text("reviewed the note; no material gap found")
            } else if checkpoint {
                route_text(r#"{"status":"done","reason":"complete"}"#)
            } else {
                let step = {
                    let mut step = self.step.lock().expect("step");
                    let current = *step;
                    *step += 1;
                    current
                };
                let spawn = |allowed: bool| ProviderOutcome {
                    finish_reason: FinishReason::ToolUse,
                    usage: Usage::reported(10, 5),
                    text: String::new(),
                    reasoning: String::new(),
                    tool_calls: vec![ToolCallDraft {
                        call_index: 10,
                        tool_name: "task.spawn".into(),
                        arguments: if allowed {
                            json!({
                                "task": "review the note for gaps",
                                "roleId": "reviewer",
                                "workspaceMode": "read_only",
                                "allowedPaths": [pet_kernel::paths::display_path(&self.workspace.join("note.txt"))],
                            })
                        } else {
                            json!({
                                "task": "review the note against the whole user goal for gaps",
                                "roleId": "reviewer",
                                "workspaceMode": "read_only",
                            })
                        },
                    }],
                    attempts: 1,
                };
                match (self.mode, step) {
                    (ReviewerCoverageFlow::UnkeyedSelector, 0)
                    | (ReviewerCoverageFlow::NarrowedAllowedPaths, 0)
                    | (ReviewerCoverageFlow::DeliveryCheckAfterReviewer, 0) => {
                        write_turn(&self.workspace, "first", 0)
                    }
                    (ReviewerCoverageFlow::NarrowedAllowedPaths, 1) => ProviderOutcome {
                        finish_reason: FinishReason::ToolUse,
                        usage: Usage::reported(10, 5),
                        text: String::new(),
                        reasoning: String::new(),
                        tool_calls: vec![ToolCallDraft {
                            call_index: 11,
                            tool_name: "fs.write".into(),
                            arguments: json!({
                                "path": pet_kernel::paths::display_path(&self.workspace.join("other.txt")),
                                "content": "second changed file",
                            }),
                        }],
                        attempts: 1,
                    },
                    (ReviewerCoverageFlow::UnkeyedSelector, 1) => spawn(false),
                    (ReviewerCoverageFlow::NarrowedAllowedPaths, 2) => spawn(true),
                    (ReviewerCoverageFlow::DeliveryCheckAfterReviewer, 1) => spawn(false),
                    (ReviewerCoverageFlow::UnkeyedSelector, 2) => ProviderOutcome {
                        finish_reason: FinishReason::ToolUse,
                        usage: Usage::reported(10, 5),
                        text: String::new(),
                        reasoning: String::new(),
                        tool_calls: vec![ToolCallDraft {
                            call_index: 12,
                            tool_name: "wait".into(),
                            arguments: json!({"timeoutMs": 30_000}),
                        }],
                        attempts: 1,
                    },
                    (ReviewerCoverageFlow::NarrowedAllowedPaths, 3)
                    | (ReviewerCoverageFlow::DeliveryCheckAfterReviewer, 2) => ProviderOutcome {
                        finish_reason: FinishReason::ToolUse,
                        usage: Usage::reported(10, 5),
                        text: String::new(),
                        reasoning: String::new(),
                        tool_calls: vec![ToolCallDraft {
                            call_index: 13,
                            tool_name: "wait".into(),
                            arguments: json!({
                                "taskId": task_id_from_request(&request)
                                    .expect("spawned task id in the parent context"),
                                "timeoutMs": 30_000,
                            }),
                        }],
                        attempts: 1,
                    },
                    (ReviewerCoverageFlow::DeliveryCheckAfterReviewer, 3) => ProviderOutcome {
                        finish_reason: FinishReason::ToolUse,
                        usage: Usage::reported(10, 5),
                        text: String::new(),
                        reasoning: String::new(),
                        tool_calls: vec![ToolCallDraft {
                            call_index: 14,
                            tool_name: "plan.update".into(),
                            arguments: json!({
                                "items": [],
                                "deliveryChecks": [{
                                    "id": "opt-polish",
                                    "requirement": "optional extra polish note",
                                    "required": false,
                                    "status": "pending"
                                }]
                            }),
                        }],
                        attempts: 1,
                    },
                    _ => route_text("final"),
                }
            };
            if !outcome.text.is_empty() {
                sink.on_text(&outcome.text);
            }
            for call in &outcome.tool_calls {
                sink.on_tool_call(call.clone());
            }
            sink.on_usage(outcome.usage.clone());
            Ok(outcome)
        })
    }
}

async fn reviewer_coverage_flow_case(
    label: &str,
    mode: ReviewerCoverageFlow,
) -> (
    pet_loop::TurnReport,
    Arc<Harness>,
    Arc<FlowReviewer>,
    PathBuf,
) {
    let root = std::env::temp_dir().join(format!(
        "fish-auto-review-flow-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();
    let provider = Arc::new(FlowReviewer::new(&workspace, mode));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.workflow = ApprovalPolicy::Allow;
    config.task_children = 2;
    config.loop_config.mode = PermissionMode::Interactive;
    config.loop_config.interactive = true;
    config.loop_config.ui_available = true;
    config.loop_config.turn_checkpoints = false;
    let harness = Arc::new(
        Harness::open(config)
            .unwrap()
            .with_provider(provider.clone()),
    );
    harness
        .store()
        .config_patch(pet_store::ConfigPatchRequest {
            namespace: ConfigService::CONNECTIONS.into(),
            expected_revision: None,
            document: json!({"fishSchool":{"enabled":true}}),
            fingerprint: json!({"test":label}),
            mutation_id: format!("mutation:{label}"),
            activation: pet_store::Activation::Applied,
        })
        .unwrap();
    let report = run_turn(
        &harness,
        &format!("turn:{label}"),
        &format!("submission:{label}"),
        "write a note",
    )
    .await;
    (report, harness, provider, root)
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_full_reviewer_awaited_without_naming_task_id_covers_the_candidate() {
    let (report, harness, provider, root) =
        reviewer_coverage_flow_case("unkeyed-wait", ReviewerCoverageFlow::UnkeyedSelector).await;
    assert_eq!(report.answer, "final", "{:?}", report.reason_codes);
    let children = harness.store().task_children(&report.turn_id).unwrap();
    assert!(
        children
            .iter()
            .any(|child| child.origin.as_deref() == Some("model_task_spawn")
                && child.role_id.as_deref() == Some("reviewer")
                && child.state == "settled"),
        "the model-spawned reviewer settled: {children:?}"
    );
    assert!(
        children
            .iter()
            .all(|child| child.origin.as_deref() != Some("auto_reviewer")),
        "an unkeyed `wait` (selector=any) plus accepted committed review covers the candidate: {children:?}"
    );
    assert_eq!(provider.review_requests(), 0);
    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_awaited_path_scoped_reviewer_does_not_cover_the_whole_delivery_review() {
    let (report, harness, provider, root) =
        reviewer_coverage_flow_case("scoped-wait", ReviewerCoverageFlow::NarrowedAllowedPaths)
            .await;
    assert_eq!(report.answer, "final", "{:?}", report.reason_codes);
    let children = harness.store().task_children(&report.turn_id).unwrap();
    let model_reviewer = children
        .iter()
        .find(|child| {
            child.origin.as_deref() == Some("model_task_spawn")
                && child.role_id.as_deref() == Some("reviewer")
        })
        .expect("model-spawned reviewer row");
    assert!(
        !model_reviewer.allowed_paths.is_empty(),
        "{model_reviewer:?}"
    );
    assert_eq!(model_reviewer.state, "settled");
    assert!(
        children
            .iter()
            .any(|child| child.origin.as_deref() == Some("auto_reviewer")),
        "a reviewer restricted by allowedPaths to one of two changed files cannot replace the whole-delivery review: {children:?}"
    );
    assert_eq!(provider.review_requests(), 1);
    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_optional_delivery_check_change_after_reviewer_keeps_auto_review_due() {
    let (report, harness, provider, root) = reviewer_coverage_flow_case(
        "plan-after-wait",
        ReviewerCoverageFlow::DeliveryCheckAfterReviewer,
    )
    .await;
    assert_eq!(report.answer, "final", "{:?}", report.reason_codes);
    let children = harness.store().task_children(&report.turn_id).unwrap();
    assert!(
        children
            .iter()
            .any(|child| child.origin.as_deref() == Some("auto_reviewer")),
        "changing plan delivery checks after the reviewer settled must keep the automatic review due: {children:?}"
    );
    assert_eq!(provider.review_requests(), 1);
    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cli_plain_prompt_serializes_original_user_text_goal_source_to_auto_reviewer() {
    let root = std::env::temp_dir().join(format!(
        "fish-review-cli-origin-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).unwrap();
    let target = workspace.join("notes.md");
    let prompt = "整理 notes.md 为会议纪要";
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![ScriptedToolCall {
            name: "fs.write".into(),
            arguments: json!({"path": pet_kernel::paths::display_path(&target), "content":"# 纪要\n- 事项"}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("已整理并写回"),
        ScriptedTurn::text(r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#),
    ])));
    let mut config = HarnessConfig::new(root.join("store"), &workspace);
    config.workflow = ApprovalPolicy::Allow;
    config.task_children = 1;
    config.loop_config.mode = PermissionMode::Interactive;
    config.loop_config.interactive = true;
    config.loop_config.ui_available = true;
    config.loop_config.turn_checkpoints = false;
    config.loop_config.source_kind = pet_kernel::SourceKind::Cli;
    config.loop_config.budget.max_model_requests = None;
    let harness = Harness::open(config)
        .unwrap()
        .with_provider(provider.clone());
    harness
        .store()
        .config_patch(pet_store::ConfigPatchRequest {
            namespace: ConfigService::CONNECTIONS.into(),
            expected_revision: None,
            document: json!({"fishSchool":{"enabled":true}}),
            fingerprint: json!({"test":"cli-goal-source"}),
            mutation_id: "mutation:school-cli-origin".into(),
            activation: pet_store::Activation::Applied,
        })
        .unwrap();
    seed_model_delegation(
        harness.store(),
        &harness.instance_identity().session_id,
        "turn:cli-origin",
    );
    let report = tokio::time::timeout(
        Duration::from_secs(20),
        harness.run_once(
            harness.instance_identity().with_turn("turn:cli-origin"),
            "submission:cli-origin",
            &json!({"text": prompt, "sourceKind": "cli"}),
            TurnControl {
                cancel: CancelToken::new(),
                display: Arc::new(NullDisplay),
                approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                steering: Arc::new(SharedSteering::new()),
            },
        ),
    )
    .await
    .expect("turn completes within watchdog")
    .expect("turn runs without error");
    assert_eq!(report.answer, "已整理并写回");
    let requests = provider.requests();
    assert_eq!(
        requests.len(),
        3,
        "parent write + draft + one reviewer answer"
    );
    let review_request = requests
        .iter()
        .find(|req| {
            req.messages
                .iter()
                .any(|m| m.text.contains("\"userGoalSource\""))
        })
        .expect("reviewer request carries userGoalSource in its review input JSON");
    let review_text = review_request
        .messages
        .iter()
        .map(|m| m.text.as_str())
        .collect::<Vec<_>>()
        .join("\n");
    assert!(
        review_text.contains("\"userGoalSource\":\"original_user_text\""),
        "plain CLI prompt must be labelled original_user_text, not fallback: {review_text}"
    );
    assert!(
        review_text.contains("\"userGoal\":\"整理 notes.md 为会议纪要\""),
        "userGoal text stays verbatim: {review_text}"
    );
    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}
