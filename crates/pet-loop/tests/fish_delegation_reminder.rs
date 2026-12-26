//! Fish school on = an authorisation, not a suggestion (2026-12-18).
//!
//! Real run S5: `fishSchool.enabled = true`, the product prompt carried the delegation
//! policy, the turn ran 5 hours / 610 requests — and never called `task.spawn` once.
//! The loop now reminds the model once, before the next request, after the first
//! mutating tool step when no `task.spawn` has been seen yet. Read-only steps, a spawn
//! already made, a school that is off and child turns do not get the reminder.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::json;

use pet_kernel::event::{Category, FinishReason};
use pet_kernel::ports::{
    BoxFut, CapabilityState, ModelCapabilities, ModelLimits, PermissionMode, Provider,
    ProviderError, ProviderOutcome, ProviderRequest, ProviderSink, ToolCallDraft, Usage,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};

const PROFILE: &str = "profile:fish-reminder";
const INSTANCE: &str = "instance:fish-reminder";
const SESSION: &str = "session:fish-reminder";
const BRANCH: &str = "branch:fish-reminder";
const REMINDER_MARK: &str = "Fish school is on";

fn temp_root(label: &str) -> PathBuf {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-loop-fish-reminder-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

struct Scripted {
    limits: ModelLimits,
    turns: Mutex<std::collections::VecDeque<ProviderOutcome>>,
    requests: Mutex<Vec<ProviderRequest>>,
    capabilities: ModelCapabilities,
}

impl Scripted {
    fn new(limits: ModelLimits, turns: Vec<ProviderOutcome>) -> Self {
        Scripted {
            limits,
            turns: Mutex::new(turns.into()),
            requests: Mutex::new(Vec::new()),
            capabilities: ModelCapabilities::declared(
                limits,
                CapabilityState::Unsupported,
                CapabilityState::Supported,
                CapabilityState::Unknown,
            ),
        }
    }

    fn request_count(&self) -> usize {
        self.requests.lock().expect("requests").len()
    }
}

impl Provider for Scripted {
    fn provider_id(&self) -> &str {
        "provider:fish-reminder"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(self.limits)
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        Some(self.capabilities)
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.requests.lock().expect("requests").push(request);
        Box::pin(async move {
            let outcome = self
                .turns
                .lock()
                .expect("script")
                .pop_front()
                .expect("the script answers every request");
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

fn outcome(
    finish_reason: FinishReason,
    text: &str,
    tool_calls: Vec<ToolCallDraft>,
) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason,
        usage: Usage::reported(10, 5),
        text: text.to_string(),
        reasoning: String::new(),
        tool_calls,
        attempts: 1,
    }
}

fn text(answer: &str) -> ProviderOutcome {
    outcome(FinishReason::Stop, answer, Vec::new())
}

fn write_call(path: &Path, content: &str) -> ProviderOutcome {
    outcome(
        FinishReason::ToolUse,
        "",
        vec![ToolCallDraft {
            call_index: 0,
            tool_name: "fs.write".to_string(),
            arguments: json!({"path": display(path), "content": content}),
        }],
    )
}

fn read_call(path: &Path) -> ProviderOutcome {
    outcome(
        FinishReason::ToolUse,
        "",
        vec![ToolCallDraft {
            call_index: 0,
            tool_name: "fs.read".to_string(),
            arguments: json!({"path": display(path)}),
        }],
    )
}

fn runner(
    store: Store,
    provider: Arc<Scripted>,
    workspace: &Path,
    root: &Path,
    fish: bool,
) -> TurnRunner {
    configured_runner(
        store,
        provider,
        workspace,
        root,
        LoopConfig {
            fish_school_enabled: fish,
            ..LoopConfig::default()
        },
    )
}

#[path = "fish_delegation_reminder/auto_review.rs"]
mod auto_review;

fn configured_runner(
    store: Store,
    provider: Arc<dyn Provider>,
    workspace: &Path,
    root: &Path,
    config: LoopConfig,
) -> TurnRunner {
    let policy = PolicyConfig::for_workspace(&display(workspace), 1)
        .journal_root(&display(&root.join("store")));
    TurnRunner::new(
        store,
        provider,
        pet_tools::registry(workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: "provider:fish-reminder".to_string(),
            model_id: "model:fish-reminder".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..config
        },
    )
}

/// A task control that accepts every spawn, so a pet-loop test can exercise the accepted-spawn
/// path without a real TaskService. The resolved role is the requested role or `planner`.
struct AcceptedSpawns {
    roles: Arc<Mutex<Vec<Option<String>>>>,
}

impl pet_tools::tasks::TaskControl for AcceptedSpawns {
    fn auto_roles(&self) -> bool {
        true
    }
    fn spawn(
        &self,
        call: pet_tools::tasks::TaskSpawnCall,
    ) -> BoxFut<'_, Result<pet_tools::tasks::TaskSpawnReply, String>> {
        Box::pin(async move {
            let role_id = call.role_id.or_else(|| Some("planner".to_string()));
            self.roles.lock().expect("roles").push(role_id.clone());
            Ok(pet_tools::tasks::TaskSpawnReply {
                task_id: "task:accepted-1".to_string(),
                status: "spawned".to_string(),
                child_session_id: "session:accepted-child".to_string(),
                granted_requests: 2,
                wall_clock_ms: 60_000,
                tool_time_ms: 30_000,
                role_id,
            })
        })
    }
    fn list(&self, _parent_turn_id: &str) -> serde_json::Value {
        json!({})
    }
    fn read(&self, _task_id: &str) -> Result<serde_json::Value, String> {
        Ok(json!({}))
    }
    fn cancel(&self, _task_id: &str) -> Result<serde_json::Value, String> {
        Ok(json!({}))
    }
    fn finish(
        &self,
        _parent_turn_id: &str,
        _background: bool,
    ) -> BoxFut<'_, Result<serde_json::Value, String>> {
        Box::pin(async { Ok(json!({})) })
    }
}

fn configured_runner_with_accepted_spawns(
    store: Store,
    provider: Arc<Scripted>,
    workspace: &Path,
    root: &Path,
    fish: bool,
) -> (TurnRunner, Arc<Mutex<Vec<Option<String>>>>) {
    let policy = PolicyConfig::for_workspace(&display(workspace), 1)
        .journal_root(&display(&root.join("store")));
    let mut registry = pet_tools::registry(workspace);
    let roles = Arc::new(Mutex::new(Vec::new()));
    pet_tools::tasks::register_tools(
        &mut registry,
        Arc::new(AcceptedSpawns {
            roles: Arc::clone(&roles),
        }),
    );
    (
        TurnRunner::new(
            store,
            provider,
            registry,
            policy,
            Arc::new(ProcessVerifier::new()),
            LoopConfig {
                provider_id: "provider:fish-reminder".to_string(),
                model_id: "model:fish-reminder".to_string(),
                mode: PermissionMode::Interactive,
                interactive: true,
                ui_available: true,
                fish_school_enabled: fish,
                ..LoopConfig::default()
            },
        ),
        roles,
    )
}

fn request_for(store: &Store, turn_id: &str, submission_id: &str, content: &str) -> TurnRequest {
    request_for_backend(
        store,
        turn_id,
        submission_id,
        content,
        "backend:local-harness",
    )
}

fn seed_model_delegation(store: &pet_store::Store, turn_id: &str) {
    let now = "2026-12-25T00:00:00.000Z".to_string();
    let task_id = format!("task:fixture-delegation:{turn_id}");
    store
        .task_record_spawn(pet_store::TaskChildRow {
            task_id: task_id.clone(),
            parent_turn_id: turn_id.to_string(),
            parent_session_id: String::new(),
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
            origin: Some("model_task_spawn".into()),
        })
        .expect("record fixture model delegation");
}

fn request_for_backend(
    store: &Store,
    turn_id: &str,
    submission_id: &str,
    content: &str,
    backend: &str,
) -> TurnRequest {
    seed_model_delegation(store, turn_id);
    let payload = json!({ "text": content });
    let identity = Identity::new(PROFILE, INSTANCE, 1, backend, SESSION, BRANCH).with_turn(turn_id);
    let dedup = DedupKey::from_identity(&identity, submission_id);
    let receipt_id = pet_store::derive_receipt_id(&dedup);
    let receipt = match store
        .accept_submission(&dedup, &payload, &receipt_id, None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("a fresh submission is accepted"),
    };
    TurnRequest {
        identity,
        submission_id: submission_id.to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: content.to_string(),
        verification: None,
        attachments: Vec::new(),
    }
}

fn control() -> TurnControl {
    TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    }
}

/// The text of every accepted user-intent note this turn wrote, in order.
fn note_texts(store: &Store) -> Vec<String> {
    store
        .read_all_events(SESSION, BRANCH)
        .expect("events")
        .into_iter()
        .filter(|event| event.category == Category::UserIntent)
        .filter_map(|event| {
            event.payload["contentRef"]["digest"]
                .as_str()
                .map(str::to_string)
        })
        .filter_map(|digest| store.get_blob(&digest).ok())
        .map(|bytes| String::from_utf8_lossy(&bytes).to_string())
        .collect()
}

#[tokio::test(flavor = "multi_thread")]
async fn a_fish_school_write_without_a_spawn_gets_one_reminder() {
    let root = temp_root("fires");
    let workspace = root.join("workspace");
    let store =
        Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).expect("store");
    let limits = ModelLimits::declared(131_072, 4_096).expect("limits");
    let target = workspace.join("note.txt");
    let provider = Arc::new(Scripted::new(
        limits,
        vec![write_call(&target, "written"), text("done")],
    ));
    let runner = runner(store.clone(), provider.clone(), &workspace, &root, true);
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:fish-fires",
                "submission:fish-fires",
                "write note.txt",
            ),
            control(),
        )
        .await
        .expect("the turn runs");

    assert_eq!(
        provider.request_count(),
        2,
        "the write round and the answer"
    );
    assert_eq!(
        std::fs::read_to_string(&target).expect("the tool wrote the file"),
        "written"
    );
    let notes = note_texts(&store);
    let reminders: Vec<&String> = notes
        .iter()
        .filter(|note| note.contains(REMINDER_MARK))
        .collect();
    assert_eq!(
        reminders.len(),
        1,
        "exactly one reminder for the first write: {notes:?}"
    );
    assert!(
        reminders[0].contains("subtask") && reminders[0].contains("task.spawn"),
        "the reminder names optional independent delegation: {}",
        reminders[0]
    );
    assert!(
        !reminders[0].to_lowercase().contains("review"),
        "the neutral delegation reminder must not push a reviewer: {}",
        reminders[0]
    );
    let _ = report;
}

#[tokio::test(flavor = "multi_thread")]
async fn a_read_only_step_does_not_trigger_the_reminder() {
    let root = temp_root("read-only");
    let workspace = root.join("workspace");
    let store =
        Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).expect("store");
    let limits = ModelLimits::declared(131_072, 4_096).expect("limits");
    let input = workspace.join("input.txt");
    std::fs::write(&input, "hello").expect("seed file");
    let provider = Arc::new(Scripted::new(limits, vec![read_call(&input), text("done")]));
    let runner = runner(store.clone(), provider.clone(), &workspace, &root, true);
    runner
        .run_turn(
            request_for(
                &store,
                "turn:fish-read",
                "submission:fish-read",
                "read input.txt",
            ),
            control(),
        )
        .await
        .expect("the turn runs");

    let notes = note_texts(&store);
    assert!(
        notes.iter().all(|note| !note.contains(REMINDER_MARK)),
        "a read-only step is not a reason to remind: {notes:?}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn a_school_that_is_off_gets_no_reminder() {
    let root = temp_root("off");
    let workspace = root.join("workspace");
    let store =
        Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).expect("store");
    let limits = ModelLimits::declared(131_072, 4_096).expect("limits");
    let target = workspace.join("note.txt");
    let provider = Arc::new(Scripted::new(
        limits,
        vec![write_call(&target, "written"), text("done")],
    ));
    let runner = runner(store.clone(), provider.clone(), &workspace, &root, false);
    runner
        .run_turn(
            request_for(
                &store,
                "turn:fish-off",
                "submission:fish-off",
                "write note.txt",
            ),
            control(),
        )
        .await
        .expect("the turn runs");

    let notes = note_texts(&store);
    assert!(
        notes.iter().all(|note| !note.contains(REMINDER_MARK)),
        "school off: no reminder note: {notes:?}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn a_change_after_a_spawn_gets_no_recheck_reminder_and_keeps_spawn_working() {
    let root = temp_root("recheck");
    let workspace = root.join("workspace");
    let store =
        Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).expect("store");
    let limits = ModelLimits::declared(131_072, 4_096).expect("limits");
    let target = workspace.join("note.txt");
    let spawn = outcome(
        FinishReason::ToolUse,
        "",
        vec![ToolCallDraft {
            call_index: 0,
            tool_name: "task.spawn".to_string(),
            arguments: json!({"task": "challenge the deliverable", "roleId": "reviewer", "workspaceMode": "read_only"}),
        }],
    );
    let provider = Arc::new(Scripted::new(
        limits,
        vec![
            write_call(&target, "first"),
            spawn,
            write_call(&target, "second"),
            text("done"),
        ],
    ));
    let (runner, roles) = configured_runner_with_accepted_spawns(
        store.clone(),
        provider.clone(),
        &workspace,
        &root,
        true,
    );
    runner
        .run_turn(
            request_for(
                &store,
                "turn:fish-recheck",
                "submission:fish-recheck",
                "write note.txt",
            ),
            control(),
        )
        .await
        .expect("the turn runs");

    let notes = note_texts(&store);
    assert!(
        notes.iter().any(|note| note.contains(REMINDER_MARK)),
        "the one neutral delegation reminder was still delivered before the spawn: {notes:?}"
    );
    assert!(
        notes
            .iter()
            .all(|note| !note.contains("changed after a subtask"))
            && notes
                .iter()
                .all(|note| !note.to_lowercase().contains("reviewer")),
        "post-spawn edits must not inject a reviewer/recheck instruction: {notes:?}"
    );
    assert_eq!(
        std::fs::read_to_string(&target).expect("post-spawn edit ran"),
        "second"
    );

    let events = store.read_all_events(SESSION, BRANCH).expect("events");
    let spawn_op = events
        .iter()
        .find(|event| {
            event.category == Category::ToolCall
                && event.payload["toolName"].as_str() == Some("task.spawn")
        })
        .and_then(|event| event.payload["operationId"].as_str())
        .expect("model task.spawn call recorded");
    let spawn_result = events
        .iter()
        .find(|event| {
            event.category == Category::ToolResult
                && event.payload["operationId"].as_str() == Some(spawn_op)
        })
        .expect("spawn tool result recorded");
    assert_eq!(
        spawn_result.payload["outcome"].as_str(),
        Some("succeeded"),
        "model-initiated task.spawn must still succeed"
    );
    assert_eq!(
        roles.lock().expect("roles").as_slice(),
        [Some("reviewer".to_string())],
        "model-requested reviewer role still reaches TaskControl"
    );
}
