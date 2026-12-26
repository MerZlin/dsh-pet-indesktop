//! Delivery-time child merge outcome handling: real conflict `not_started`, `prepare` refusal
//! after an earlier succeeded op, single auto-rework bound + honest partial/pending facts,
//! budget close shared judgment, successful merge verification and cancellation priority.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};

use pet_harness::child_results::StoreChildResults;
use pet_harness::config_service::{ConfigService, LiveState, PatchReply, PatchRequest};
use pet_harness::tasks::{
    ChildRunContext, ChildRunOutcome, ChildRunner, ParentScope, ResultKind, SpawnRequest,
    TaskBudget, TaskConfig, TaskService, TaskWiring, VerificationState, WorkspaceMode,
};
use pet_kernel::event::{Category, TerminalState};
use pet_kernel::ports::{BoxFut, ToolExecution, Verifier, VerifyContext, VerifyMode, VerifySpec};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity, Verdict};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};
use pet_tools::task_merge::MergeProposal;
use pet_tools::tasks::{
    BatchReply, MergeReadiness, TaskBatchCall, TaskControl, TaskReadRequest, TaskResumeCall,
    TaskResumeReply, TaskSendCall, TaskSendReply, TaskSpawnCall, TaskSpawnReply,
};

const TURN: &str = "turn:delivery-merge";
const SESSION: &str = "session:delivery-merge";
const PROFILE: &str = "profile:delivery-merge";
const INSTANCE: &str = "instance:delivery-merge";
const SUBMISSION: &str = "submission:delivery-merge";

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-delivery-merge-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn open_store(root: &Path) -> Store {
    Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1)).expect("store opens")
}

fn seed_connections(store: &Store) {
    std::env::set_var(
        pet_harness::provider_factory::credential_env_name("conn:main"),
        "test-key-for-delivery-merge",
    );
    let document = json!({
        "connections": [{
            "connectionId": "conn:main",
            "label": "main",
            "protocol": "openai_chat",
            "baseUrl": "http://127.0.0.1:9/v1",
            "credentialRef": "provider/main",
            "models": [{"id": "main-model", "facts": {
                "contextWindow": {"value": 131072, "source": "user"},
                "maxOutputTokens": {"value": 8192, "source": "user"},
                "toolCalling": {"state": "supported", "source": "user"}
            }}]
        }],
        "assistantModelRef": {"connectionId": "conn:main", "modelId": "main-model"},
        "fishSchool": {"enabled": true},
    });
    let service = ConfigService::new(store.clone());
    let current = service
        .get(ConfigService::CONNECTIONS)
        .expect("read connections")
        .map(|row| row.revision);
    match service
        .patch(
            PatchRequest {
                namespace: ConfigService::CONNECTIONS.to_string(),
                expected_revision: current,
                patch: document,
                mutation_id: format!("mutation:dm-{}", pet_kernel::time::now_epoch_millis()),
            },
            &LiveState::idle(),
        )
        .expect("patch runs")
    {
        PatchReply::Committed(_) => {}
        PatchReply::Conflict(_) => panic!("connections patch conflicted"),
    }
}

struct MapChildRunner {
    files_by_instruction: HashMap<String, Vec<(String, String)>>,
    workspace: PathBuf,
}

impl ChildRunner for MapChildRunner {
    fn run(&self, ctx: ChildRunContext, _cancel: CancelToken) -> BoxFut<'_, ChildRunOutcome> {
        let files = self
            .files_by_instruction
            .get(&ctx.instruction)
            .cloned()
            .unwrap_or_default();
        Box::pin(async move {
            for (relative, content) in &files {
                let target = ctx.workspace_root.join(relative);
                if let Some(parent) = target.parent() {
                    std::fs::create_dir_all(parent).expect("child write parent");
                }
                std::fs::write(&target, content.as_bytes()).expect("child write");
            }
            let changed_paths = TaskService::changes_of(&ctx, &ctx.workspace_root);
            ChildRunOutcome {
                kind: ResultKind::Committed,
                summary: format!("child wrote {} file(s)", files.len()),
                changed_paths,
                artifact_refs: Vec::new(),
                verification_state: VerificationState::Unverified,
            }
        })
    }

    fn workspace_root(&self) -> Option<PathBuf> {
        Some(self.workspace.clone())
    }
}

struct InterceptControl {
    inner: Arc<dyn TaskControl>,
    proposal_errors_left: AtomicUsize,
    proposal_error_always: AtomicBool,
    commit_calls: AtomicU64,
    cancel_on_commit: Mutex<Option<CancelToken>>,
}

impl TaskControl for InterceptControl {
    fn spawn(&self, call: TaskSpawnCall) -> BoxFut<'_, Result<TaskSpawnReply, String>> {
        self.inner.spawn(call)
    }

    fn prepare_merge<'a>(
        &'a self,
        identity: &'a pet_kernel::Identity,
    ) -> BoxFut<'a, Result<MergeReadiness, String>> {
        self.inner.prepare_merge(identity)
    }

    fn merge_proposal(
        &self,
        identity: &pet_kernel::Identity,
        digest: &str,
    ) -> Result<MergeProposal, String> {
        let fail_once = self
            .proposal_errors_left
            .fetch_update(Ordering::SeqCst, Ordering::SeqCst, |left| {
                left.checked_sub(1)
            })
            .is_ok();
        if fail_once || self.proposal_error_always.load(Ordering::SeqCst) {
            return Err("injected task.merge proposal failure at prepare".to_string());
        }
        self.inner.merge_proposal(identity, digest)
    }

    fn recheck_merge(&self, identity: &pet_kernel::Identity, digest: &str) -> Result<(), String> {
        self.inner.recheck_merge(identity, digest)
    }

    fn commit_merge(&self, identity: &pet_kernel::Identity, digest: &str) -> ToolExecution {
        self.commit_calls.fetch_add(1, Ordering::SeqCst);
        if let Some(token) = self.cancel_on_commit.lock().expect("cancel lock").take() {
            token.cancel(
                "user stop during delivery merge",
                &pet_kernel::time::now_rfc3339_millis(),
            );
        }
        self.inner.commit_merge(identity, digest)
    }

    fn spawn_batch(&self, call: TaskBatchCall) -> BoxFut<'_, Result<BatchReply, String>> {
        self.inner.spawn_batch(call)
    }

    fn resume(&self, call: TaskResumeCall) -> BoxFut<'_, Result<TaskResumeReply, String>> {
        self.inner.resume(call)
    }

    fn send(&self, call: TaskSendCall) -> BoxFut<'_, Result<TaskSendReply, String>> {
        self.inner.send(call)
    }

    fn auto_roles(&self) -> bool {
        self.inner.auto_roles()
    }

    fn list(&self, parent_turn_id: &str) -> Value {
        self.inner.list(parent_turn_id)
    }

    fn read(&self, task_id: &str) -> Result<Value, String> {
        self.inner.read(task_id)
    }

    fn read_in_scope(
        &self,
        request: &TaskReadRequest,
        identity: &pet_kernel::Identity,
    ) -> Result<Value, String> {
        self.inner.read_in_scope(request, identity)
    }

    fn cancel(&self, task_id: &str) -> Result<Value, String> {
        self.inner.cancel(task_id)
    }

    fn finish(&self, parent_turn_id: &str, background: bool) -> BoxFut<'_, Result<Value, String>> {
        self.inner.finish(parent_turn_id, background)
    }
}

struct CountingVerifier {
    inner: ProcessVerifier,
    runs: AtomicU64,
}

impl CountingVerifier {
    fn new() -> Self {
        Self {
            inner: ProcessVerifier::new(),
            runs: AtomicU64::new(0),
        }
    }

    fn runs(&self) -> u64 {
        self.runs.load(Ordering::SeqCst)
    }
}

impl Verifier for CountingVerifier {
    fn verify<'a>(
        &'a self,
        ctx: VerifyContext,
    ) -> BoxFut<'a, Result<pet_kernel::ports::VerificationOutcome, String>> {
        self.runs.fetch_add(1, Ordering::SeqCst);
        self.inner.verify(ctx)
    }
}

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    service: Arc<TaskService>,
    control: Arc<InterceptControl>,
    verifier: Arc<CountingVerifier>,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

impl Fixture {
    fn identity(&self) -> Identity {
        Identity::new(
            PROFILE,
            INSTANCE,
            1,
            "backend:local-harness",
            SESSION,
            "branch:main",
        )
        .with_turn(TURN)
    }

    fn new(label: &str, children: Vec<(&str, Vec<(&str, &str)>)>) -> Self {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        let store = open_store(&root);
        seed_connections(&store);
        let files_by_instruction = children
            .into_iter()
            .map(|(instruction, files)| {
                (
                    instruction.to_string(),
                    files
                        .into_iter()
                        .map(|(p, c)| (p.to_string(), c.to_string()))
                        .collect(),
                )
            })
            .collect::<HashMap<_, Vec<(String, String)>>>();
        let runner = Arc::new(MapChildRunner {
            files_by_instruction,
            workspace: workspace.clone(),
        });
        let service = TaskService::new(TaskConfig::new(4), runner, root.join("tasks"))
            .with_store(store.clone());
        let bridge: Arc<dyn TaskControl> = Arc::new(pet_harness::tasks::TaskControlBridge::new(
            Arc::clone(&service),
            TaskWiring::default(),
        ));
        let control = Arc::new(InterceptControl {
            inner: bridge,
            proposal_errors_left: AtomicUsize::new(0),
            proposal_error_always: AtomicBool::new(false),
            commit_calls: AtomicU64::new(0),
            cancel_on_commit: Mutex::new(None),
        });
        Self {
            root,
            workspace,
            store,
            service,
            control,
            verifier: Arc::new(CountingVerifier::new()),
        }
    }

    async fn spawn_child(&self, instruction: &str) -> String {
        let receipt = self
            .service
            .spawn(
                &ParentScope::turn(TURN, SESSION, self.workspace.clone(), 32),
                SpawnRequest {
                    task: instruction.to_string(),
                    workspace_mode: WorkspaceMode::IsolatedWrite,
                    allowed_paths: Vec::new(),
                    budget: TaskBudget::requests(4),
                    deadline_ms: None,
                    role_id: None,
                    detach: false,
                    origin: Default::default(),
                },
            )
            .await
            .expect("spawn child");
        let result = self
            .service
            .wait_evaluator(&receipt.task_id)
            .await
            .expect("child settled");
        assert_eq!(result.kind, ResultKind::Committed, "{result:?}");
        receipt.task_id
    }

    fn tools(&self) -> pet_kernel::ports::ToolRegistry {
        let mut tools = pet_tools::registry(&self.workspace);
        pet_tools::tasks::register_tools(&mut tools, self.control.clone());
        tools
    }

    async fn run_parent(
        &self,
        turns: Vec<ScriptedTurn>,
        verification: Option<VerifySpec>,
        max_model_requests: Option<u64>,
        cancel: CancelToken,
    ) -> (pet_loop::TurnReport, Arc<ScriptedProvider>) {
        let identity = self.identity();
        self.store
            .record_turn_start(&identity, TURN, Some(SUBMISSION))
            .expect("turn start");
        self.service
            .begin_turn(TURN, self.workspace.clone(), Some(32))
            .expect("parent pool");

        let provider = Arc::new(ScriptedProvider::new(Script::new(turns)));
        let mut config = LoopConfig {
            provider_id: provider.script().provider_id.clone(),
            model_id: provider.script().model_id.clone(),
            mode: pet_kernel::ports::PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            fish_school_enabled: false,
            turn_checkpoints: false,
            environment_tail: false,
            ..LoopConfig::default()
        };
        config.budget.max_tokens = None;
        config.budget.max_model_requests = max_model_requests;
        config.budget.max_wall_clock_ms = 600_000;
        config.wall_clock_explicit = true;

        let runner = TurnRunner::new(
            self.store.clone(),
            provider.clone() as Arc<dyn pet_kernel::ports::Provider>,
            self.tools(),
            PolicyConfig::for_workspace(&display(&self.workspace), 1)
                .journal_root(&display(&self.root.join("store"))),
            self.verifier.clone(),
            config,
        )
        .with_child_results(Arc::new(StoreChildResults::new(self.store.clone())));

        let text = "deliver the swarm result";
        let mut payload = json!({"text": text});
        if let Some(spec) = &verification {
            payload["verification"] = serde_json::to_value(spec).expect("spec json");
        }
        let dedup = DedupKey::from_identity(&identity, SUBMISSION);
        let receipt = match self
            .store
            .accept_submission(
                &dedup,
                &payload,
                &format!("receipt:{}", SUBMISSION.replace(':', "-")),
                None,
            )
            .expect("accept submission")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("submission conflict"),
        };
        let request = TurnRequest {
            identity: identity.clone(),
            submission_id: SUBMISSION.to_string(),
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: text.to_string(),
            verification,
            attachments: Vec::new(),
        };
        let control = TurnControl {
            cancel,
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        };
        let report = runner
            .run_turn(request, control)
            .await
            .expect("turn runs to completion");
        (report, provider)
    }

    fn delivery_payload(&self) -> Value {
        let events = self
            .store
            .read_published_turn_events(&self.identity(), TURN, Category::Delivery)
            .expect("read delivery events");
        events
            .last()
            .expect("turn wrote a delivery record")
            .payload
            .clone()
    }

    fn pending_items_text(&self, report: &pet_loop::TurnReport) -> String {
        let delivery = self.delivery_payload();
        let mut parts: Vec<String> = Vec::new();
        if let Some(items) = delivery.get("pendingItems").and_then(Value::as_array) {
            for item in items {
                if let Some(text) = item.as_str() {
                    parts.push(text.to_string());
                }
            }
        }
        if let Some(items) = report
            .terminal_event
            .payload
            .get("pendingItems")
            .and_then(Value::as_array)
        {
            for item in items {
                if let Some(text) = item.as_str() {
                    parts.push(text.to_string());
                }
            }
        }
        parts.join("\n")
    }
}

fn verify_spec_for_file(workspace: &Path, file: &Path, content: &str) -> VerifySpec {
    VerifySpec {
        mode: VerifyMode::Command,
        command: vec![
            "cmd".to_string(),
            "/c".to_string(),
            "type".to_string(),
            pet_kernel::paths::native_path(&display(file)),
        ],
        cwd: workspace.to_path_buf(),
        expect_exit_code: 0,
        expect_file: Some(file.to_path_buf()),
        expect_digest: Some(pet_kernel::canonical::sha256_digest(content.as_bytes())),
        artifacts: Vec::new(),
    }
}

fn tool_call(name: &str, arguments: Value) -> ScriptedTurn {
    ScriptedTurn::tool_use(vec![ScriptedToolCall {
        name: name.to_string(),
        arguments,
        delay_ms: None,
    }])
}

fn assert_no_false_no_criterion(report: &pet_loop::TurnReport, pending_text: &str) {
    assert!(
        !pending_text.contains("no verification spec was supplied")
            && !pending_text.contains("pass `verification` in the submission"),
        "must not blame a missing verification spec for an uncommitted merge: {pending_text}"
    );
    for reason in &report.reason_codes {
        let detail = reason.detail.as_deref().unwrap_or("");
        assert!(
            !detail.contains("no verification spec was supplied"),
            "reason code {} mislabels merge failure: {detail}",
            reason.code
        );
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn conflict_merge_gives_model_conflict_round_and_runs_declared_verifier() {
    let f = Fixture::new(
        "conflict-rework",
        vec![
            ("child A job", vec![("shared.txt", "child-A")]),
            ("child B job", vec![("shared.txt", "child-B")]),
        ],
    );
    f.spawn_child("child A job").await;
    f.spawn_child("child B job").await;

    let resolved = "resolved-by-parent";
    let spec = verify_spec_for_file(&f.workspace, &f.workspace.join("shared.txt"), resolved);
    let (report, provider) = f
        .run_parent(
            vec![
                ScriptedTurn::text("draft before conflict"),
                tool_call(
                    "fs.write",
                    json!({"path": display(&f.workspace.join("shared.txt")), "content": resolved}),
                ),
                ScriptedTurn::text("final answer after resolving merge conflict"),
            ],
            Some(spec),
            None,
            CancelToken::new(),
        )
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "expected rework then verified Completed, got {:?} reasons {:?}",
        report.terminal_state,
        report.reason_codes
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    assert_eq!(
        f.verifier.runs(),
        1,
        "declared verifier must run once, not be skipped"
    );

    let requests = provider.requests();
    assert_eq!(
        requests.len(),
        3,
        "expected draft, conflict-rework fs.write, final answer (3 requests), got {}",
        requests.len()
    );
    let rework_prompt_text: String = requests[1]
        .messages
        .iter()
        .map(|m| m.text.as_str())
        .collect::<Vec<_>>()
        .join("\n");
    assert!(
        rework_prompt_text.contains("merge conflict") && rework_prompt_text.contains("candidates"),
        "the model's rework round must carry the merge conflict tool result with candidates; got:\n{rework_prompt_text}"
    );
    assert_eq!(
        std::fs::read_to_string(f.workspace.join("shared.txt")).expect("resolved file"),
        resolved,
        "conflicted child merge must not overwrite the model's conflict resolution"
    );
    let pending_text = f.pending_items_text(&report);
    assert_no_false_no_criterion(&report, &pending_text);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn prepare_rejection_after_succeeded_tool_is_not_mistaken_for_committed_merge() {
    let f = Fixture::new(
        "prepare-fail-once",
        vec![(
            "child writes added",
            vec![("child-added.txt", "from-child")],
        )],
    );
    let child_task = f.spawn_child("child writes added").await;
    f.control.proposal_errors_left.store(1, Ordering::SeqCst);

    let spec = verify_spec_for_file(
        &f.workspace,
        &f.workspace.join("child-added.txt"),
        "from-child",
    );
    let note_path = f.workspace.join("parent-note.txt");
    let (report, provider) = f
        .run_parent(
            vec![
                tool_call(
                    "fs.write",
                    json!({"path": display(&note_path), "content": "earlier success"}),
                ),
                ScriptedTurn::text("draft after earlier tool success"),
                ScriptedTurn::text("answer after merge prepare refusal"),
            ],
            Some(spec),
            None,
            CancelToken::new(),
        )
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "after one prepare refusal and a rework round, the retry merge should commit and verify: {:?}",
        report.reason_codes
    );
    assert_eq!(
        std::fs::read_to_string(f.workspace.join("child-added.txt")).expect("merged child file"),
        "from-child",
        "the child file must really be merged, not skipped behind the earlier fs.write success"
    );
    let rows = f.store.task_results(TURN).expect("task results");
    let row = rows
        .iter()
        .find(|row| row.task_id == child_task)
        .expect("child result row");
    assert!(
        row.merge_committed_at.is_some(),
        "merge_committed_at must be recorded"
    );
    assert_eq!(
        provider.requests().len(),
        3,
        "one rework round was expected"
    );
    assert_eq!(f.verifier.runs(), 1);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn persistent_prepare_rejection_is_not_masked_by_earlier_succeeded_operation() {
    let f = Fixture::new(
        "prepare-fail-always",
        vec![(
            "child writes unmerged",
            vec![("never-merged.txt", "child-bytes")],
        )],
    );
    f.spawn_child("child writes unmerged").await;
    f.control
        .proposal_error_always
        .store(true, Ordering::SeqCst);
    std::fs::write(f.workspace.join("report.txt"), "pre-existing report").expect("seed report");
    let spec = verify_spec_for_file(
        &f.workspace,
        &f.workspace.join("report.txt"),
        "pre-existing report",
    );

    let note_path = f.workspace.join("parent-note.txt");
    let (report, _provider) = f
        .run_parent(
            vec![
                tool_call(
                    "fs.write",
                    json!({"path": display(&note_path), "content": "succeeded write"}),
                ),
                ScriptedTurn::text("draft 1"),
                ScriptedTurn::text("draft 2 after rework"),
                ScriptedTurn::text("extra script guard"),
            ],
            Some(spec),
            None,
            CancelToken::new(),
        )
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    let delivery = f.delivery_payload();
    assert_eq!(
        delivery.get("partial").and_then(Value::as_bool),
        Some(true),
        "a merge that never committed cannot ship a non-partial delivery behind an earlier fs.write success: {delivery}"
    );
    let pending_text = f.pending_items_text(&report);
    assert!(
        pending_text.contains("delivery-time child merge (task.merge) did not commit")
            && pending_text.contains("has not been merged"),
        "pending facts must name both the failed merge and unmerged child results: {pending_text}"
    );
    assert!(!f.workspace.join("never-merged.txt").exists());
    assert_no_false_no_criterion(&report, &pending_text);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn repeated_merge_failure_allows_only_one_auto_rework_and_reports_partial_pending() {
    let f = Fixture::new(
        "repeat-conflict-bounded",
        vec![
            ("child A repeat", vec![("shared.txt", "A-version")]),
            ("child B repeat", vec![("shared.txt", "B-version")]),
        ],
    );
    f.spawn_child("child A repeat").await;
    f.spawn_child("child B repeat").await;
    std::fs::write(f.workspace.join("report.txt"), "baseline report").expect("seed report");
    let spec = verify_spec_for_file(
        &f.workspace,
        &f.workspace.join("report.txt"),
        "baseline report",
    );

    let (report, provider) = f
        .run_parent(
            vec![
                ScriptedTurn::text("draft 1"),
                ScriptedTurn::text("draft 2 after seeing conflict"),
                ScriptedTurn::text("must not be requested"),
                ScriptedTurn::text("guard 4"),
            ],
            Some(spec),
            None,
            CancelToken::new(),
        )
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(
        provider.requests().len(),
        2,
        "same failing merge must open at most one automatic model rework round"
    );
    assert_eq!(
        f.control.commit_calls.load(Ordering::SeqCst),
        2,
        "merge proposal must run at most initial + once after the rework round"
    );
    assert_eq!(f.verifier.runs(), 1);
    let delivery = f.delivery_payload();
    assert_eq!(
        delivery.get("partial").and_then(Value::as_bool),
        Some(true),
        "unmerged child work must mark delivery partial: {delivery}"
    );
    let pending_text = f.pending_items_text(&report);
    assert!(
        pending_text.contains("delivery-time child merge (task.merge) did not commit")
            && pending_text.contains("has not been merged")
            && pending_text.contains("quiescence_pending"),
        "delivery/terminal must carry real merge-pending facts: {pending_text}"
    );
    assert_no_false_no_criterion(&report, &pending_text);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn budget_boundary_after_merge_failure_closes_partial_with_merge_pending() {
    let f = Fixture::new(
        "budget-merge-failure",
        vec![
            ("budget child A", vec![("shared.txt", "budget-A")]),
            ("budget child B", vec![("shared.txt", "budget-B")]),
        ],
    );
    f.spawn_child("budget child A").await;
    f.spawn_child("budget child B").await;
    std::fs::write(f.workspace.join("report.txt"), "verified baseline").expect("seed report");
    let spec = verify_spec_for_file(
        &f.workspace,
        &f.workspace.join("report.txt"),
        "verified baseline",
    );

    let (report, provider) = f
        .run_parent(
            vec![
                ScriptedTurn::text("answer at request ceiling"),
                ScriptedTurn::text("budget wrap-up answer"),
            ],
            Some(spec),
            Some(1),
            CancelToken::new(),
        )
        .await;

    assert!(
        matches!(
            report.terminal_state,
            TerminalState::Completed | TerminalState::BudgetExhausted
        ),
        "budget close with merge conflict must close in a budget/verified state, never inconclusive Failed: {:?}",
        report.reason_codes
    );
    assert!(
        provider.requests().len() <= 2,
        "budget boundary must not buy extra merge-rework work rounds beyond wrap-up"
    );
    let delivery = f.delivery_payload();
    assert_eq!(
        delivery.get("partial").and_then(Value::as_bool),
        Some(true),
        "uncommitted merge at budget close must keep delivery partial: {delivery}"
    );
    let pending_text = f.pending_items_text(&report);
    assert!(
        pending_text.contains("delivery-time child merge (task.merge) did not commit")
            && pending_text.contains("has not been merged"),
        "budget close must carry merge-not-committed and unmerged pending facts: {pending_text}"
    );
    assert_no_false_no_criterion(&report, &pending_text);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn successful_delivery_merge_runs_verifier_and_completes_cleanly() {
    let f = Fixture::new(
        "merge-success",
        vec![("child success job", vec![("merged.txt", "from-child")])],
    );
    f.spawn_child("child success job").await;
    let spec = verify_spec_for_file(&f.workspace, &f.workspace.join("merged.txt"), "from-child");
    let (report, provider) = f
        .run_parent(
            vec![ScriptedTurn::text("answer with clean merge")],
            Some(spec),
            None,
            CancelToken::new(),
        )
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Completed,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.verification_verdict, Some(Verdict::Verified));
    assert_eq!(f.verifier.runs(), 1);
    assert_eq!(provider.requests().len(), 1);
    assert_eq!(f.control.commit_calls.load(Ordering::SeqCst), 1);
    assert_eq!(
        std::fs::read_to_string(f.workspace.join("merged.txt")).expect("merged file"),
        "from-child"
    );
    let delivery = f.delivery_payload();
    assert_eq!(
        delivery.get("partial").and_then(Value::as_bool),
        Some(false)
    );
    let pending_text = f.pending_items_text(&report);
    assert!(
        !pending_text.contains("quiescence_pending") && !pending_text.contains("did not commit"),
        "clean merge must not leave a merge-pending note: {pending_text}"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cancel_during_delivery_merge_commit_wins_over_rework_and_verification() {
    let f = Fixture::new(
        "merge-cancel-priority",
        vec![
            ("cancel child A", vec![("shared.txt", "cancel-A")]),
            ("cancel child B", vec![("shared.txt", "cancel-B")]),
        ],
    );
    f.spawn_child("cancel child A").await;
    f.spawn_child("cancel child B").await;
    let token = CancelToken::new();
    *f.control.cancel_on_commit.lock().expect("cancel lock") = Some(token.clone());
    std::fs::write(f.workspace.join("report.txt"), "must not verify").expect("seed report");
    let spec = verify_spec_for_file(
        &f.workspace,
        &f.workspace.join("report.txt"),
        "must not verify",
    );

    let (report, provider) = f
        .run_parent(
            vec![
                ScriptedTurn::text("draft before cancel"),
                ScriptedTurn::text("must not run after cancel"),
                ScriptedTurn::text("must not run guard"),
            ],
            Some(spec),
            None,
            token,
        )
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Cancelled,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(
        provider.requests().len(),
        1,
        "cancel must prevent any rework round"
    );
    assert_eq!(
        f.verifier.runs(),
        0,
        "cancel must prevent verifier from running"
    );
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn budget_close_shared_check_catches_prepare_rejection_after_succeeded_tool() {
    let f = Fixture::new(
        "budget-prepare-refusal-last",
        vec![(
            "budget child writes",
            vec![("unmerged-budget.txt", "bytes")],
        )],
    );
    f.spawn_child("budget child writes").await;
    f.control
        .proposal_error_always
        .store(true, Ordering::SeqCst);
    std::fs::write(f.workspace.join("report.txt"), "budget report body").expect("seed report");
    let spec = verify_spec_for_file(
        &f.workspace,
        &f.workspace.join("report.txt"),
        "budget report body",
    );
    let a_path = f.workspace.join("a.txt");
    let b_path = f.workspace.join("b.txt");

    let (report, _provider) = f
        .run_parent(
            vec![
                tool_call(
                    "fs.write",
                    json!({"path": display(&a_path), "content": "one"}),
                ),
                tool_call(
                    "fs.write",
                    json!({"path": display(&b_path), "content": "two"}),
                ),
                ScriptedTurn::text("wrap-up text after budget stop"),
            ],
            Some(spec),
            Some(2),
            CancelToken::new(),
        )
        .await;

    let delivery = f.delivery_payload();
    assert_eq!(
        delivery.get("partial").and_then(Value::as_bool),
        Some(true),
        "budget close must keep partial when merge never ran: {delivery}"
    );
    let pending_text = f.pending_items_text(&report);
    assert!(
        pending_text.contains("delivery-time child merge (task.merge) did not commit")
            && pending_text.contains("has not been merged"),
        "run_delivery_merge_proposals must not let an earlier fs.write Succeeded mask the prepare refusal: {pending_text}"
    );
    assert!(!f.workspace.join("unmerged-budget.txt").exists());
    assert_no_false_no_criterion(&report, &pending_text);
}
