//! A forked child inherits the parent's durable Plan snapshot as well as its live block.
//!
//! The regression: the model context inherited the parent's `plan.current` block through
//! canonical lineage, and `plan.update` derived its next revision from `writer_history_events`,
//! but turn-start recovery read only the child's own branch. The reviewer and stop checkpoint
//! therefore saw no delivery checks and revision 0 until the child happened to write a plan.

use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};

use pet_kernel::event::{Category, FinishReason};
use pet_kernel::ports::{
    BoxFut, CapabilityState, ModelCapabilities, ModelLimits, PermissionMode, Provider,
    ProviderError, ProviderOutcome, ProviderRequest, ProviderSink, Role, ToolCallDraft, Usage,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, FishReviewPort, FishReviewRequest, LoopConfig, ProcessVerifier,
    ScriptedBroker, SharedSteering, TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{BranchForkRequest, Store, StoreOptions};

const PROFILE: &str = "profile:plan-fork-recovery";
const INSTANCE: &str = "instance:plan-fork-recovery";
const SESSION: &str = "session:plan-fork-recovery";

fn temp_root(label: &str) -> PathBuf {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-loop-plan-fork-recovery-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn open_store(root: &Path) -> Store {
    Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).expect("store opens")
}

fn identity(branch: &str, turn: &str) -> Identity {
    Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        SESSION,
        branch,
    )
    .with_turn(turn)
}

struct Scripted {
    limits: ModelLimits,
    turns: Mutex<VecDeque<ProviderOutcome>>,
    requests: Mutex<Vec<ProviderRequest>>,
    capabilities: ModelCapabilities,
}

impl Scripted {
    fn new(turns: Vec<ProviderOutcome>) -> Self {
        let limits = ModelLimits::declared(131_072, 4_096).expect("limits");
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

    fn requests(&self) -> Vec<ProviderRequest> {
        self.requests.lock().expect("requests").clone()
    }
}

impl Provider for Scripted {
    fn provider_id(&self) -> &str {
        "provider:plan-fork-recovery"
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

#[derive(Debug)]
struct CleanReview {
    requests: Mutex<Vec<FishReviewRequest>>,
}

impl CleanReview {
    fn new() -> Self {
        CleanReview {
            requests: Mutex::new(Vec::new()),
        }
    }

    fn take(&self) -> Vec<FishReviewRequest> {
        std::mem::take(&mut *self.requests.lock().expect("review requests"))
    }
}

impl FishReviewPort for CleanReview {
    fn review(&self, request: FishReviewRequest) -> BoxFut<'_, Result<Option<String>, String>> {
        self.requests.lock().expect("review requests").push(request);
        Box::pin(async {
            Ok(Some(
                r#"{"verdict":"no_gap","findings":[],"unchecked":[],"nextCheck":[]}"#.to_string(),
            ))
        })
    }
}

fn text(answer: &str) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::Stop,
        usage: Usage::reported(10, 5),
        text: answer.to_string(),
        reasoning: String::new(),
        tool_calls: Vec::new(),
        attempts: 1,
    }
}

fn tool_call(name: &str, arguments: Value) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(10, 5),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![ToolCallDraft {
            call_index: 0,
            tool_name: name.to_string(),
            arguments,
        }],
        attempts: 1,
    }
}

fn d1_arguments() -> Value {
    json!({
        "items": [{"id": "a", "text": "write the report", "status": "pending"}],
        "deliveryChecks": [{
            "id": "D1",
            "requirement": "deliver report.md",
            "required": true,
            "status": "pending",
        }],
    })
}

fn runner(
    store: Store,
    provider: Arc<Scripted>,
    workspace: &Path,
    root: &Path,
    fish: bool,
    checkpoints: bool,
    port: Option<Arc<dyn FishReviewPort>>,
) -> TurnRunner {
    let policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(workspace), 1)
        .journal_root(&pet_kernel::paths::display_path(&root.join("store")));
    TurnRunner::new(
        store,
        provider,
        pet_tools::registry(workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: "provider:plan-fork-recovery".to_string(),
            model_id: "model:plan-fork-recovery".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            turn_checkpoints: checkpoints,
            fish_school_enabled: fish,
            fish_review: port,
            environment_tail: false,
            ..LoopConfig::default()
        },
    )
}

fn request_for(
    store: &Store,
    branch: &str,
    turn_id: &str,
    submission_id: &str,
    content: &str,
) -> TurnRequest {
    let payload = json!({ "text": content });
    let turn = identity(branch, turn_id);
    let dedup = DedupKey::from_identity(&turn, submission_id);
    let receipt_id = pet_store::derive_receipt_id(&dedup);
    let receipt = match store
        .accept_submission(&dedup, &payload, &receipt_id, None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("a fresh submission is accepted"),
    };
    TurnRequest {
        identity: turn,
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

async fn run_simple(
    store: &Store,
    workspace: &Path,
    root: &Path,
    request: TurnRequest,
    script: Vec<ProviderOutcome>,
) {
    let provider = Arc::new(Scripted::new(script));
    let runner = runner(
        store.clone(),
        provider.clone(),
        workspace,
        root,
        false,
        false,
        None,
    );
    runner
        .run_turn(request, control())
        .await
        .expect("turn runs");
    drop(runner);
    drop(provider);
}

/// Parent records D1, writes an anchor message, and forks `branch:child` in front of it.
async fn parent_d1_and_fork(label: &str) -> (PathBuf, Store, PathBuf) {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    let store = open_store(&root);
    run_simple(
        &store,
        &workspace,
        &root,
        request_for(
            &store,
            "branch:parent",
            "turn:parent-plan",
            "submission:parent-plan",
            "plan the work",
        ),
        vec![
            tool_call("plan.update", d1_arguments()),
            text("parent planned"),
        ],
    )
    .await;
    run_simple(
        &store,
        &workspace,
        &root,
        request_for(
            &store,
            "branch:parent",
            "turn:anchor",
            "submission:anchor",
            "anchor message",
        ),
        vec![text("anchor reply")],
    )
    .await;
    let anchor_identity = identity("branch:parent", "turn:anchor");
    let anchor = store
        .read_all_events(SESSION, "branch:parent")
        .expect("parent events")
        .into_iter()
        .find(|event| {
            event.category == Category::UserIntent
                && event.identity.turn_id.as_deref() == Some("turn:anchor")
        })
        .expect("anchor intent");
    store
        .record_branch_fork(BranchForkRequest::recall(
            &anchor_identity,
            "event:fork-child",
            "branch:child",
            "turn:anchor",
            &anchor.event_id,
        ))
        .expect("fork");
    (root, store, workspace)
}

fn seed_model_delegation_row(store: &pet_store::Store, turn_id: &str) {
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

/// A child turn writes a file and proposes delivery without any `plan.update`. The stop
/// checkpoint runs first, then the automatic reviewer. Returns both sets of requests.
async fn run_child_delivery(
    store: &Store,
    workspace: &Path,
    root: &Path,
    turn_id: &str,
    submission_id: &str,
    file_content: &str,
) -> (Vec<FishReviewRequest>, Vec<ProviderRequest>) {
    let provider = Arc::new(Scripted::new(vec![
        tool_call(
            "fs.write",
            json!({
                "path": pet_kernel::paths::display_path(&workspace.join("report.md")),
                "content": file_content,
            }),
        ),
        text("child delivered the report"),
        text(r#"{"status":"blocked","reason":"delivery checks remain pending"}"#),
    ]));
    seed_model_delegation_row(store, turn_id);
    let port = Arc::new(CleanReview::new());
    let runner = runner(
        store.clone(),
        provider.clone(),
        workspace,
        root,
        true,
        true,
        Some(port.clone()),
    );
    runner
        .run_turn(
            request_for(
                store,
                "branch:child",
                turn_id,
                submission_id,
                "deliver report.md",
            ),
            control(),
        )
        .await
        .expect("child turn runs");
    let reviews = port.take();
    let requests = provider.requests();
    drop(runner);
    drop(provider);
    (reviews, requests)
}

fn checkpoint_instruction(requests: &[ProviderRequest]) -> String {
    requests
        .iter()
        .filter_map(|request| request.messages.last())
        .filter(|message| {
            message.role == Role::System
                && message
                    .text
                    .starts_with("Act as the turn's stop checkpoint")
        })
        .map(|message| message.text.clone())
        .next()
        .expect("a checkpoint request was made")
}

fn assert_reviewer_has_d1(request: &FishReviewRequest, revision: u64) {
    let checks = request
        .delivery_checks
        .as_ref()
        .expect("the reviewer receives the effective plan checks");
    assert_eq!(
        checks["planRevision"],
        json!(revision),
        "the reviewer receives the plan revision: {checks}"
    );
    let required = checks["required"].as_array().expect("required checks");
    assert_eq!(required.len(), 1, "{checks}");
    assert_eq!(required[0]["id"], "D1", "{checks}");
    assert_eq!(required[0]["requirement"], "deliver report.md", "{checks}");
}

fn assert_checkpoint_has_d1(instruction: &str, revision: u64) {
    assert!(
        instruction.contains(&format!("\"planRevision\":{revision}")),
        "the checkpoint receives the plan revision: {instruction}"
    );
    assert!(
        instruction.contains("\"id\":\"D1\"") && instruction.contains("deliver report.md"),
        "the checkpoint receives D1: {instruction}"
    );
}

fn assert_checkpoint_has_no_checks(instruction: &str) {
    assert!(
        !instruction.contains("Plan delivery checks"),
        "cleared checks are not offered to the checkpoint: {instruction}"
    );
    assert!(
        !instruction.contains("deliver report.md") && !instruction.contains("\"D1\""),
        "no cleared check leaks into the checkpoint: {instruction}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn forked_child_recovery_feeds_inherited_checks_to_reviewer_and_checkpoint() {
    let (root, store, workspace) = parent_d1_and_fork("reviewer-checkpoint").await;

    let (reviews, requests) = run_child_delivery(
        &store,
        &workspace,
        &root,
        "turn:child",
        "submission:child",
        "v1",
    )
    .await;
    assert_eq!(reviews.len(), 1, "the child delivery is reviewed");
    assert_reviewer_has_d1(&reviews[0], 1);
    assert_checkpoint_has_d1(&checkpoint_instruction(&requests), 1);

    // Restart: a new store handle and turn session recover the same inherited plan.
    drop(store);
    let reopened = open_store(&root);
    let (reviews, requests) = run_child_delivery(
        &reopened,
        &workspace,
        &root,
        "turn:child-restart",
        "submission:child-restart",
        "v2",
    )
    .await;
    assert_eq!(reviews.len(), 1, "the restarted delivery is reviewed");
    assert_reviewer_has_d1(&reviews[0], 1);
    assert_checkpoint_has_d1(&checkpoint_instruction(&requests), 1);

    drop(reopened);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn a_parent_plan_update_after_the_fork_cut_does_not_leak_into_the_child() {
    let (root, store, workspace) = parent_d1_and_fork("post-cut").await;

    run_simple(
        &store,
        &workspace,
        &root,
        request_for(
            &store,
            "branch:parent",
            "turn:parent-after-fork",
            "submission:parent-after-fork",
            "update the parent plan",
        ),
        vec![
            tool_call(
                "plan.update",
                json!({
                    "items": [{"id": "a", "text": "write the report", "status": "completed"}],
                    "deliveryChecks": [{
                        "id": "D2",
                        "requirement": "post-fork parent requirement",
                        "required": true,
                        "status": "pending",
                    }],
                }),
            ),
            text("parent updated"),
        ],
    )
    .await;

    let (reviews, requests) = run_child_delivery(
        &store,
        &workspace,
        &root,
        "turn:child",
        "submission:child",
        "v1",
    )
    .await;
    assert_eq!(reviews.len(), 1);
    assert_reviewer_has_d1(&reviews[0], 1);
    assert_eq!(
        reviews[0].delivery_checks.as_ref().expect("checks")["required"][0]["id"],
        "D1",
        "the parent's post-cut D2 must not be inherited"
    );
    let checkpoint = checkpoint_instruction(&requests);
    assert_checkpoint_has_d1(&checkpoint, 1);
    assert!(
        !checkpoint.contains("D2") && !checkpoint.contains("post-fork parent requirement"),
        "the parent's post-cut requirement must not reach the child's checkpoint: {checkpoint}"
    );

    drop(store);
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread")]
async fn child_items_only_update_keeps_inherited_checks_and_explicit_empty_clears_them() {
    let (root, store, workspace) = parent_d1_and_fork("items-clear").await;

    run_simple(
        &store,
        &workspace,
        &root,
        request_for(
            &store,
            "branch:child",
            "turn:child-items",
            "submission:child-items",
            "update the items only",
        ),
        vec![
            tool_call(
                "plan.update",
                json!({"items": [{"id": "b", "text": "child work", "status": "in_progress"}]}),
            ),
            text("items updated"),
        ],
    )
    .await;

    drop(store);
    let reopened = open_store(&root);
    let (reviews, requests) = run_child_delivery(
        &reopened,
        &workspace,
        &root,
        "turn:child-after-items",
        "submission:child-after-items",
        "v1",
    )
    .await;
    assert_eq!(reviews.len(), 1);
    assert_reviewer_has_d1(&reviews[0], 2);
    assert_checkpoint_has_d1(&checkpoint_instruction(&requests), 2);

    run_simple(
        &reopened,
        &workspace,
        &root,
        request_for(
            &reopened,
            "branch:child",
            "turn:child-clear",
            "submission:child-clear",
            "clear the delivery checks",
        ),
        vec![
            tool_call(
                "plan.update",
                json!({
                    "items": [{"id": "b", "text": "child work", "status": "in_progress"}],
                    "deliveryChecks": [],
                }),
            ),
            text("checks cleared"),
        ],
    )
    .await;

    drop(reopened);
    let reopened = open_store(&root);
    let (reviews, requests) = run_child_delivery(
        &reopened,
        &workspace,
        &root,
        "turn:child-after-clear",
        "submission:child-after-clear",
        "v2",
    )
    .await;
    assert_eq!(reviews.len(), 1);
    assert!(
        reviews[0].delivery_checks.is_none(),
        "an explicit empty list clears the inherited checks for the reviewer: {:?}",
        reviews[0].delivery_checks
    );
    assert_checkpoint_has_no_checks(&checkpoint_instruction(&requests));

    drop(reopened);
    let _ = std::fs::remove_dir_all(root);
}
