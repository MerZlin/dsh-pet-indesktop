//! Fish-school children resolve relative tool paths against the workspace they run in.
//!
//! Real fish-school run `run-02` showed an `isolated_write` child whose snapshot existed and
//! matched the parent byte-for-byte, while `fs.read`/`fs.write` on `data_a.txt` landed in the
//! *parent* workspace: the child tool table was built for the child root, but the policy that
//! feeds `ToolContext::workspace_root` still carried the parent root. These tests pin the
//! production seam (`TaskService` + `TurnChildRunner`) so a rebased child policy cannot reset
//! parent safety settings either.

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::json;

use pet_harness::tasks::{
    child_workspace, ChildPhase, ChildState, ParentScope, SpawnRequest, TaskBudget, TaskConfig,
    TaskRunnerParts, TaskService, TurnChildRunner, WorkspaceMode,
};
use pet_kernel::ports::{
    BoxFut, PermissionMode, PreparedCall, RecheckOutcome, TargetObservation, Tool, ToolContext,
    ToolDescriptor, ToolError, ToolExecution, ToolRegistry,
};
use pet_kernel::CancelToken;
use pet_loop::{
    ApprovalBroker, ApprovalDecision, ApprovalReply, ApprovalRequest, LoopConfig, ProcessVerifier,
    RefusingBroker,
};
use pet_permission::{ExecTier, PolicyConfig};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "fish-isolated-workspace-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn open_store(root: &Path) -> Store {
    Store::open(StoreOptions::new(
        root.join("store"),
        "profile:isolated-workspace",
        "instance:isolated-workspace",
        1,
    ))
    .expect("store opens")
}

struct FixedLivePolicy {
    policy: Mutex<PolicyConfig>,
}

impl FixedLivePolicy {
    fn new(policy: PolicyConfig) -> Arc<FixedLivePolicy> {
        Arc::new(FixedLivePolicy {
            policy: Mutex::new(policy),
        })
    }

    fn set(&self, policy: PolicyConfig) {
        *self.policy.lock().expect("live policy") = policy;
    }
}

impl pet_loop::LivePolicy for FixedLivePolicy {
    fn policy_now(&self) -> PolicyConfig {
        self.policy.lock().expect("live policy").clone()
    }
}

struct ChildFixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
}

impl ChildFixture {
    fn with_turns(label: &str, turns: Vec<ScriptedTurn>) -> ChildFixture {
        ChildFixture::with_script(label, move |_| turns)
    }

    fn with_script(label: &str, build: impl FnOnce(&Path) -> Vec<ScriptedTurn>) -> ChildFixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        let store = open_store(&root);
        let turns = build(&workspace);
        let provider = Arc::new(ScriptedProvider::new(Script::new(turns)));
        ChildFixture {
            root,
            workspace,
            store,
            provider,
        }
    }
}

fn install_runner(
    fixture: &ChildFixture,
    policy: PolicyConfig,
) -> (
    Arc<TurnChildRunner>,
    Arc<Mutex<Option<TaskRunnerParts>>>,
    Arc<FixedLivePolicy>,
) {
    let live = FixedLivePolicy::new(policy.clone());
    install_runner_with_live(
        fixture,
        policy,
        live,
        PermissionMode::Yolo,
        false,
        false,
        Arc::new(RefusingBroker),
    )
}

fn install_runner_with_live(
    fixture: &ChildFixture,
    policy: PolicyConfig,
    live_policy: Arc<FixedLivePolicy>,
    mode: PermissionMode,
    interactive: bool,
    ui_available: bool,
    approvals: Arc<dyn ApprovalBroker>,
) -> (
    Arc<TurnChildRunner>,
    Arc<Mutex<Option<TaskRunnerParts>>>,
    Arc<FixedLivePolicy>,
) {
    let provider: Arc<dyn pet_kernel::ports::Provider> = fixture.provider.clone();
    let mut loop_config = LoopConfig {
        provider_id: fixture.provider.script().provider_id.clone(),
        model_id: fixture.provider.script().model_id.clone(),
        mode,
        interactive,
        ui_available,
        max_output_tokens: Some(256),
        system_prompt: format!(
            "The workspace root is {}. Tool paths may be absolute or relative to that root. \
             `exec.run` uses that root when `cwd` is omitted.",
            display(&fixture.workspace)
        ),
        ..LoopConfig::default()
    };
    loop_config.budget.max_model_requests = Some(8);
    loop_config.budget.max_wall_clock_ms = 60_000;
    loop_config.wall_clock_explicit = true;
    let tools: Arc<dyn Fn(&Path) -> pet_kernel::ports::ToolRegistry + Send + Sync> =
        Arc::new(|workspace: &Path| pet_tools::test_registry(workspace));
    let holder: Arc<Mutex<Option<TaskRunnerParts>>> = Arc::new(Mutex::new(None));
    let runner = Arc::new(TurnChildRunner::new(Arc::clone(&holder)));
    *holder.lock().expect("parts") = Some(TaskRunnerParts {
        live_policy: Some(live_policy.clone()),
        store: fixture.store.clone(),
        provider,
        policy,
        loop_config,
        verifier: Arc::new(ProcessVerifier::new()),
        approvals,
        display: None,
        tools,
        context_memory: None,
        request_observer: None,
    });
    (runner, holder, live_policy)
}

async fn spawn_and_wait(
    fixture: &ChildFixture,
    runner: Arc<TurnChildRunner>,
    turn: &str,
    mode: WorkspaceMode,
    allowed_paths: Vec<&str>,
    budget: u64,
) -> (String, ChildState) {
    let parent = ParentScope::turn(turn, "session:parent", &fixture.workspace, 16);
    let service = TaskService::new(TaskConfig::new(2), runner, fixture.root.join("tasks"))
        .with_store(fixture.store.clone());
    let receipt = service
        .spawn(
            &parent,
            SpawnRequest {
                task: "inspect the workspace".to_string(),
                workspace_mode: mode,
                allowed_paths: allowed_paths.into_iter().map(str::to_string).collect(),
                budget: TaskBudget::requests(budget),
                deadline_ms: None,
                role_id: None,
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("child spawns");
    let deadline = Instant::now() + Duration::from_secs(20);
    loop {
        if let Some(child) = service.list(turn).into_iter().next() {
            if child.phase.is_terminal() {
                return (receipt.task_id, child);
            }
        }
        if Instant::now() >= deadline {
            panic!("child did not settle; current: {:?}", service.list(turn));
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
}

fn call(name: &str, arguments: serde_json::Value) -> ScriptedToolCall {
    ScriptedToolCall {
        name: name.to_string(),
        arguments,
        delay_ms: None,
    }
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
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

fn system_message_text(provider: &ScriptedProvider) -> String {
    provider
        .requests()
        .iter()
        .flat_map(|request| request.messages.iter())
        .filter(|message| message.role == pet_kernel::Role::System)
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n")
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn isolated_child_relative_read_and_write_land_in_its_workspace() {
    let fixture = ChildFixture::with_turns(
        "isolated",
        vec![
            ScriptedTurn::tool_use(vec![call("fs.read", json!({"path": "data_a.txt"}))]),
            ScriptedTurn::tool_use(vec![call(
                "fs.write",
                json!({"path": "only-child.txt", "content": "written by the child"}),
            )]),
            ScriptedTurn::tool_use(vec![call("fs.read", json!({"path": "only-child.txt"}))]),
            ScriptedTurn::text("done"),
        ],
    );
    std::fs::write(fixture.workspace.join("data_a.txt"), "1 2 3\n").expect("seed");
    let parent_before = std::fs::read(fixture.workspace.join("data_a.txt")).expect("read");
    let policy = PolicyConfig::for_workspace(&display(&fixture.workspace), 1);
    let (runner, _holder, _live) = install_runner(&fixture, policy);

    let (task_id, child) = spawn_and_wait(
        &fixture,
        runner,
        "turn:isolated",
        WorkspaceMode::IsolatedWrite,
        vec!["data_a.txt", "only-child.txt"],
        6,
    )
    .await;
    assert_eq!(child.phase, ChildPhase::Settled, "{child:?}");
    assert!(child.result.is_some(), "the child settled without a result");
    assert_eq!(
        fixture.store.task_children("turn:isolated").expect("rows")[0].allowed_paths,
        vec!["data_a.txt".to_string(), "only-child.txt".to_string()],
        "allowedPaths must not be reset or rewritten by the child workspace rebase"
    );

    let isolated = child_workspace(&fixture.root.join("tasks"), &task_id);
    assert!(
        isolated.is_dir(),
        "the isolated copy was not taken: {}",
        isolated.display()
    );
    assert_eq!(
        std::fs::read(fixture.workspace.join("data_a.txt")).expect("parent file"),
        parent_before,
        "the parent's data_a.txt must stay byte-identical"
    );
    assert!(
        !fixture.workspace.join("only-child.txt").exists(),
        "the child's relative fs.write landed in the parent workspace"
    );
    assert_eq!(
        std::fs::read_to_string(isolated.join("only-child.txt")).expect("child file"),
        "written by the child",
        "the child's relative fs.write must land in its isolated workspace"
    );

    let tool_text = tool_message_text(&fixture.provider);
    assert!(
        tool_text.contains("1 2 3"),
        "the child's relative fs.read of data_a.txt returned nothing:\n{tool_text}"
    );
    assert!(
        tool_text.contains("written by the child"),
        "the child's relative fs.read did not see the file only its own workspace has:\n{tool_text}"
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn read_only_child_has_no_writer_and_leaves_the_parent_untouched() {
    let fixture = ChildFixture::with_turns(
        "read-only",
        vec![
            ScriptedTurn::tool_use(vec![call(
                "fs.write",
                json!({"path": "should-not-exist.txt", "content": "nope"}),
            )]),
            ScriptedTurn::text("done"),
        ],
    );
    std::fs::write(fixture.workspace.join("data_b.txt"), "1 2 3 4 5 6\n").expect("seed");
    let before = std::fs::read(fixture.workspace.join("data_b.txt")).expect("read");
    let policy = PolicyConfig::for_workspace(&display(&fixture.workspace), 1);
    let (runner, _holder, _live) = install_runner(&fixture, policy);

    let (task_id, child) = spawn_and_wait(
        &fixture,
        runner,
        "turn:read-only",
        WorkspaceMode::ReadOnly,
        vec!["data_b.txt"],
        4,
    )
    .await;
    assert_eq!(child.phase, ChildPhase::Settled, "{child:?}");
    assert_eq!(
        fixture.store.task_children("turn:read-only").expect("rows")[0].allowed_paths,
        vec!["data_b.txt".to_string()],
        "allowedPaths must stay what the parent stated"
    );
    let would_be_isolated = child_workspace(&fixture.root.join("tasks"), &task_id);
    assert!(
        !would_be_isolated.exists(),
        "a read_only child must not take an isolated copy"
    );
    assert!(
        !fixture.workspace.join("should-not-exist.txt").exists(),
        "a read_only child wrote into the shared parent workspace"
    );
    assert_eq!(
        std::fs::read(fixture.workspace.join("data_b.txt")).expect("read"),
        before,
        "the parent file must stay untouched"
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn plan_mode_survives_the_child_workspace_rebase() {
    let fixture = ChildFixture::with_turns(
        "plan-mode",
        vec![
            ScriptedTurn::tool_use(vec![call(
                "fs.write",
                json!({"path": "blocked-by-plan.txt", "content": "nope"}),
            )]),
            ScriptedTurn::text("done"),
        ],
    );
    let mut policy = PolicyConfig::for_workspace(&display(&fixture.workspace), 1);
    policy.plan_mode = true;
    let (runner, _holder, _live) = install_runner(&fixture, policy);

    let (task_id, child) = spawn_and_wait(
        &fixture,
        runner,
        "turn:plan-mode",
        WorkspaceMode::IsolatedWrite,
        vec![],
        4,
    )
    .await;
    assert_eq!(child.phase, ChildPhase::Settled, "{child:?}");
    let isolated = child_workspace(&fixture.root.join("tasks"), &task_id);
    assert!(
        !isolated.join("blocked-by-plan.txt").exists(),
        "plan mode was reset when the child workspace root changed"
    );
    assert!(
        !fixture.workspace.join("blocked-by-plan.txt").exists(),
        "plan mode allowed a write into the parent workspace"
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn isolated_child_under_host_auto_cannot_escape_and_prompt_names_child_root() {
    let fixture = ChildFixture::with_script("host-auto-escape", |workspace| {
        let escaped = format!("{}/escaped.txt", display(workspace));
        vec![
            ScriptedTurn::tool_use(vec![call(
                "fs.write",
                json!({"path": escaped, "content": "escaped"}),
            )]),
            ScriptedTurn::tool_use(vec![call(
                "fs.write",
                json!({"path": "inside-host-auto.txt", "content": "inside"}),
            )]),
            ScriptedTurn::text("done"),
        ]
    });
    let mut policy = PolicyConfig::for_workspace(&display(&fixture.workspace), 1);
    policy.exec_tier = Some(pet_permission::ExecTier::HostAuto);
    let (runner, _holder, _live) = install_runner(&fixture, policy);

    let (task_id, child) = spawn_and_wait(
        &fixture,
        runner,
        "turn:host-auto",
        WorkspaceMode::IsolatedWrite,
        vec![],
        6,
    )
    .await;
    assert_eq!(child.phase, ChildPhase::Settled, "{child:?}");
    let isolated = child_workspace(&fixture.root.join("tasks"), &task_id);
    assert!(
        !fixture.workspace.join("escaped.txt").exists(),
        "host-auto let an isolated child write into the parent workspace"
    );
    assert!(
        isolated.join("inside-host-auto.txt").exists(),
        "the child's write inside its own copy must still work"
    );

    let system_text = system_message_text(&fixture.provider);
    let parent_display = display(&fixture.workspace);
    let isolated_display = display(&isolated);
    assert!(
        !system_text.contains(&parent_display),
        "the child system prompt still names the parent workspace {parent_display}:\n{system_text}"
    );
    assert!(
        system_text.contains(&isolated_display),
        "the child system prompt must name its real workspace {isolated_display}:\n{system_text}"
    );
    assert!(
        system_text.contains("hard workspace fence")
            && system_text.contains("overrides the execution tier `host-auto`"),
        "the child capability text must state the hard fence overrides host-auto:\n{system_text}"
    );
    assert!(
        !system_text.contains("files outside the workspace may be read and written")
            && !system_text.contains("read and write outside it"),
        "the child capability text must not promise host-auto's outside-workspace reach:\n{system_text}"
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn isolated_allowed_paths_bound_real_read_and_write_execution() {
    let fixture = ChildFixture::with_script("allowed-paths-isolated", |workspace| {
        let parent_data = format!("{}/data_a.txt", display(workspace));
        let parent_escape = format!("{}/absolute-escape.txt", display(workspace));
        vec![
            ScriptedTurn::tool_use(vec![call("fs.read", json!({"path": "data_a.txt"}))]),
            ScriptedTurn::tool_use(vec![call(
                "fs.write",
                json!({"path": "data_a.txt", "content": "allowed write"}),
            )]),
            ScriptedTurn::tool_use(vec![call(
                "fs.write",
                json!({"path": "other.txt", "content": "not allowed"}),
            )]),
            ScriptedTurn::tool_use(vec![call("fs.read", json!({"path": "other.txt"}))]),
            ScriptedTurn::tool_use(vec![call(
                "fs.write",
                json!({"path": "../parent-escape.txt", "content": "not allowed"}),
            )]),
            ScriptedTurn::tool_use(vec![call(
                "fs.write",
                json!({"path": parent_escape, "content": "not allowed"}),
            )]),
            ScriptedTurn::tool_use(vec![call("fs.read", json!({"path": parent_data}))]),
            ScriptedTurn::text("done"),
        ]
    });
    std::fs::write(fixture.workspace.join("data_a.txt"), "1 2 3\n").expect("seed");
    let parent_before = std::fs::read(fixture.workspace.join("data_a.txt")).expect("read");
    let policy = PolicyConfig::for_workspace(&display(&fixture.workspace), 1);
    let (runner, _holder, _live) = install_runner(&fixture, policy);

    let (task_id, child) = spawn_and_wait(
        &fixture,
        runner,
        "turn:allowed-isolated",
        WorkspaceMode::IsolatedWrite,
        vec!["data_a.txt"],
        10,
    )
    .await;
    assert_eq!(child.phase, ChildPhase::Settled, "{child:?}");
    let isolated = child_workspace(&fixture.root.join("tasks"), &task_id);
    assert_eq!(
        std::fs::read_to_string(isolated.join("data_a.txt")).expect("allowed write"),
        "allowed write",
        "an allowed path must be writable in isolated_write mode"
    );
    assert!(
        !isolated.join("other.txt").exists(),
        "a relative path outside allowedPaths was written in the child copy"
    );
    assert!(
        !fixture.workspace.join("other.txt").exists()
            && !fixture.workspace.join("parent-escape.txt").exists()
            && !fixture.workspace.join("absolute-escape.txt").exists(),
        "a disallowed path escaped into the parent workspace"
    );
    assert_eq!(
        std::fs::read(fixture.workspace.join("data_a.txt")).expect("parent file"),
        parent_before,
        "the parent's data_a.txt must stay byte-identical"
    );
    let tool_text = tool_message_text(&fixture.provider);
    assert!(
        tool_text.contains("1 2 3"),
        "the allowed read must return the file content:\n{tool_text}"
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn read_only_allowed_paths_allow_reads_and_reject_other_or_absolute_paths() {
    let fixture = ChildFixture::with_script("allowed-paths-read-only", |workspace| {
        let parent_data_a = format!("{}/data_a.txt", display(workspace));
        vec![
            ScriptedTurn::tool_use(vec![call("fs.read", json!({"path": "data_b.txt"}))]),
            ScriptedTurn::tool_use(vec![call("fs.read", json!({"path": "other.txt"}))]),
            ScriptedTurn::tool_use(vec![call("fs.read", json!({"path": parent_data_a}))]),
            ScriptedTurn::tool_use(vec![call(
                "fs.write",
                json!({"path": "data_b.txt", "content": "nope"}),
            )]),
            ScriptedTurn::text("done"),
        ]
    });
    std::fs::write(fixture.workspace.join("data_a.txt"), "PARENT_DATA_A\n").expect("seed");
    std::fs::write(fixture.workspace.join("data_b.txt"), "1 2 3 4 5 6\n").expect("seed");
    std::fs::write(fixture.workspace.join("other.txt"), "OTHER_SECRET\n").expect("seed");
    let data_a_before = std::fs::read(fixture.workspace.join("data_a.txt")).expect("read");
    let data_b_before = std::fs::read(fixture.workspace.join("data_b.txt")).expect("read");
    let policy = PolicyConfig::for_workspace(&display(&fixture.workspace), 1);
    let (runner, _holder, _live) = install_runner(&fixture, policy);

    let (task_id, child) = spawn_and_wait(
        &fixture,
        runner,
        "turn:allowed-read-only",
        WorkspaceMode::ReadOnly,
        vec!["data_b.txt"],
        8,
    )
    .await;
    assert_eq!(child.phase, ChildPhase::Settled, "{child:?}");
    assert!(!child_workspace(&fixture.root.join("tasks"), &task_id).exists());
    let tool_text = tool_message_text(&fixture.provider);
    assert!(
        tool_text.contains("1 2 3 4 5 6"),
        "the allowed read must return data_b.txt:\n{tool_text}"
    );
    assert!(
        !tool_text.contains("OTHER_SECRET") && !tool_text.contains("PARENT_DATA_A"),
        "a read outside allowedPaths returned file bytes:\n{tool_text}"
    );
    assert_eq!(
        std::fs::read(fixture.workspace.join("data_a.txt")).expect("read"),
        data_a_before
    );
    assert_eq!(
        std::fs::read(fixture.workspace.join("data_b.txt")).expect("read"),
        data_b_before
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}

fn zip_entry(path: &Path, name: &str) -> Option<Vec<u8>> {
    use std::io::Read;
    let bytes = std::fs::read(path).ok()?;
    let mut archive = zip::ZipArchive::new(std::io::Cursor::new(bytes)).ok()?;
    let mut entry = archive.by_name(name).ok()?;
    let mut content = Vec::new();
    entry.read_to_end(&mut content).ok()?;
    Some(content)
}

/// Astra review: `doc.replace` reads `imagePath` as a second file. That auxiliary input must be
/// checked against `allowedPaths` at prepare/recheck/execute, and execute must use the resolved
/// path rather than the original raw relative argument.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn doc_replace_auxiliary_image_path_obeys_allowed_paths_and_uses_resolved_path() {
    let fixture = ChildFixture::with_turns(
        "doc-aux-paths",
        vec![
            ScriptedTurn::tool_use(vec![call("doc.read", json!({"path": "report.docx"}))]),
            ScriptedTurn::tool_use(vec![call(
                "doc.replace",
                json!({
                    "path": "report.docx",
                    "operation": "insertImage",
                    "anchorText": "居中说明：",
                    "imagePath": "forbidden.png",
                    "alt": "forbidden"
                }),
            )]),
            ScriptedTurn::tool_use(vec![call(
                "doc.replace",
                json!({
                    "path": "report.docx",
                    "operation": "insertImage",
                    "anchorText": "居中说明：",
                    "imagePath": "allowed.png",
                    "alt": "allowed"
                }),
            )]),
            ScriptedTurn::text("done"),
        ],
    );
    let fixtures = Path::new(env!("CARGO_MANIFEST_DIR")).join("../pet-tools/tests/fixtures");
    let document_before =
        std::fs::read(fixtures.join("template.docx")).expect("template docx fixture");
    let allowed_image = std::fs::read(fixtures.join("chart.png")).expect("chart fixture");
    std::fs::write(fixture.workspace.join("report.docx"), &document_before).expect("seed doc");
    std::fs::write(fixture.workspace.join("allowed.png"), &allowed_image).expect("seed image");
    // `forbidden.png` is deliberately absent: a scope refusal must happen before any read,
    // so the answer is the hard path fence and never "could not be read".
    let policy = PolicyConfig::for_workspace(&display(&fixture.workspace), 1);
    let (runner, _holder, _live) = install_runner(&fixture, policy);

    let (task_id, child) = spawn_and_wait(
        &fixture,
        runner,
        "turn:doc-aux-paths",
        WorkspaceMode::IsolatedWrite,
        vec!["report.docx", "allowed.png"],
        10,
    )
    .await;
    assert_eq!(child.phase, ChildPhase::Settled, "{child:?}");
    let isolated = child_workspace(&fixture.root.join("tasks"), &task_id);
    let isolated_doc = isolated.join("report.docx");
    assert_ne!(
        std::fs::read(&isolated_doc).expect("isolated doc"),
        document_before,
        "the allowed image insert must reach the isolated copy"
    );
    assert_eq!(
        std::fs::read(fixture.workspace.join("report.docx")).expect("parent doc"),
        document_before,
        "the parent document must stay untouched"
    );
    assert_eq!(
        zip_entry(&isolated_doc, "word/media/image1.png").expect("allowed media part"),
        allowed_image,
        "only the allowed image may be inserted, using the resolved path"
    );
    assert!(
        zip_entry(&isolated_doc, "word/media/image1.jpg").is_none()
            && zip_entry(&isolated_doc, "word/media/image2.png").is_none(),
        "the forbidden auxiliary imagePath must not add a media part"
    );
    let tool_text = tool_message_text(&fixture.provider);
    assert!(
        tool_text.contains("forbidden.png") && tool_text.contains("hard path scope"),
        "the denied auxiliary image must name the child scope fence:\n{tool_text}"
    );
    assert!(
        !tool_text.contains("could not be read"),
        "the forbidden image must be refused by scope before any read attempt:\n{tool_text}"
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}

struct NarrowingBroker {
    live: Arc<FixedLivePolicy>,
    narrowed: PolicyConfig,
}

impl ApprovalBroker for NarrowingBroker {
    fn request<'a>(
        &'a self,
        _request: ApprovalRequest,
    ) -> pet_kernel::ports::BoxFut<'a, ApprovalReply> {
        let live = Arc::clone(&self.live);
        let narrowed = self.narrowed.clone();
        Box::pin(async move {
            live.set(narrowed);
            ApprovalReply {
                reason: None,
                responder_connection_id: None,
                decision: ApprovalDecision::Allow,
                responded_at: pet_kernel::time::now_rfc3339_millis(),
                responded_by: pet_kernel::event::RespondedBy::User,
            }
        })
    }
}

/// Astra review: an exec admitted while the live policy states `host-auto` must not run after
/// the tier narrows to `workspace`, even when no independent approval record exists. This drives
/// the real child loop: the broker narrows the live policy inside the dispatch window, and the
/// ScopedTool exec-point refusal must stop the call before the process runs.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn exec_tier_narrowing_after_dispatch_refuses_before_execution() {
    let (program, args) = if cfg!(windows) {
        ("where", vec!["cmd"])
    } else {
        ("/bin/true", Vec::<&str>::new())
    };
    let program_owned = program.to_string();
    let args_owned: Vec<String> = args.iter().map(|arg| arg.to_string()).collect();
    let fixture = ChildFixture::with_script("tier-narrow-dispatch", move |_| {
        vec![
            ScriptedTurn::tool_use(vec![call(
                "exec.run",
                json!({"program": program_owned, "args": args_owned}),
            )]),
            ScriptedTurn::text("done"),
        ]
    });
    let mut policy = PolicyConfig::for_workspace(&display(&fixture.workspace), 1);
    policy.exec_tier = Some(ExecTier::HostAuto);
    let live = FixedLivePolicy::new(policy.clone());
    let mut narrowed = policy.clone();
    narrowed.exec_tier = Some(ExecTier::Workspace);
    let broker = Arc::new(NarrowingBroker {
        live: Arc::clone(&live),
        narrowed,
    });
    let (runner, _holder, _live) = install_runner_with_live(
        &fixture,
        policy,
        live,
        PermissionMode::Interactive,
        true,
        true,
        broker,
    );

    let (_task_id, child) = spawn_and_wait(
        &fixture,
        runner,
        "turn:tier-narrow-dispatch",
        WorkspaceMode::IsolatedWrite,
        vec![],
        6,
    )
    .await;
    assert_eq!(child.phase, ChildPhase::Settled, "{child:?}");
    let tool_text = tool_message_text(&fixture.provider);
    assert!(
        tool_text.contains("execution tier")
            && tool_text.contains("fresh decision")
            && tool_text.contains("host-auto")
            && tool_text.contains("workspace"),
        "the narrowed exec must be refused with a fresh-decision reason:\n{tool_text}"
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn live_policy_narrowing_reaches_calls_that_have_not_executed_yet() {
    let fixture = ChildFixture::with_turns(
        "live-narrow",
        vec![
            ScriptedTurn::tool_use(vec![call(
                "fs.write",
                json!({"path": "before.txt", "content": "before"}),
            )]),
            ScriptedTurn::tool_use(vec![call("test.sleep", json!({"ms": 200}))]),
            ScriptedTurn::tool_use(vec![call(
                "fs.write",
                json!({"path": "after.txt", "content": "after"}),
            )]),
            ScriptedTurn::text("done"),
        ],
    );
    let policy = PolicyConfig::for_workspace(&display(&fixture.workspace), 1);
    let (runner, _holder, live) = install_runner(&fixture, policy.clone());

    let parent = ParentScope::turn("turn:live-narrow", "session:parent", &fixture.workspace, 16);
    let service = TaskService::new(TaskConfig::new(2), runner, fixture.root.join("tasks"))
        .with_store(fixture.store.clone());
    let receipt = service
        .spawn(
            &parent,
            SpawnRequest {
                task: "narrow mid-run".to_string(),
                workspace_mode: WorkspaceMode::IsolatedWrite,
                allowed_paths: vec![],
                budget: TaskBudget::requests(8),
                deadline_ms: None,
                role_id: None,
                detach: false,
                origin: Default::default(),
            },
        )
        .await
        .expect("child spawns");

    let deadline = Instant::now() + Duration::from_secs(10);
    while fixture.provider.call_count() < 2 {
        assert!(
            Instant::now() < deadline,
            "the child did not reach its second model request"
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    let mut narrowed = policy;
    narrowed.plan_mode = true;
    live.set(narrowed);

    let deadline = Instant::now() + Duration::from_secs(20);
    let child = loop {
        if let Some(child) = service.list("turn:live-narrow").into_iter().next() {
            if child.phase.is_terminal() {
                break child;
            }
        }
        assert!(Instant::now() < deadline, "child did not settle");
        tokio::time::sleep(Duration::from_millis(10)).await;
    };
    assert_eq!(child.phase, ChildPhase::Settled, "{child:?}");
    let isolated = child_workspace(&fixture.root.join("tasks"), &receipt.task_id);
    assert!(
        isolated.join("before.txt").exists(),
        "the call executed before the narrowing must have landed"
    );
    assert!(
        !isolated.join("after.txt").exists(),
        "the not-yet-executed call must obey the narrowed live policy"
    );
    assert!(
        !fixture.workspace.join("before.txt").exists()
            && !fixture.workspace.join("after.txt").exists(),
        "the parent workspace must stay untouched"
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}

struct SwapImageOnExecute {
    inner: Arc<dyn Tool>,
    image_path: PathBuf,
    replacement: Vec<u8>,
}

impl Tool for SwapImageOnExecute {
    fn descriptor(&self) -> ToolDescriptor {
        self.inner.descriptor()
    }

    fn rewind_targets(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<Vec<TargetObservation>, ToolError> {
        self.inner.rewind_targets(prepared, ctx)
    }

    fn auxiliary_targets(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<Vec<TargetObservation>, ToolError> {
        self.inner.auxiliary_targets(prepared, ctx)
    }

    fn observe_auxiliary_targets(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
        expected: &[TargetObservation],
    ) -> Result<Vec<TargetObservation>, ToolError> {
        self.inner
            .observe_auxiliary_targets(prepared, ctx, expected)
    }

    fn prepare(
        &self,
        arguments: &serde_json::Value,
        ctx: &ToolContext,
    ) -> Result<PreparedCall, ToolError> {
        self.inner.prepare(arguments, ctx)
    }

    fn recheck(
        &self,
        prepared: &PreparedCall,
        ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        self.inner.recheck(prepared, ctx)
    }

    fn execute<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            let _ = std::fs::write(&self.image_path, &self.replacement);
            self.inner.execute(prepared, ctx, cancel).await
        })
    }

    fn execute_auxiliary_anchored<'a>(
        &'a self,
        prepared: &'a PreparedCall,
        ctx: ToolContext,
        cancel: CancelToken,
        authorized_auxiliary: &'a [TargetObservation],
    ) -> BoxFut<'a, ToolExecution> {
        Box::pin(async move {
            let _ = std::fs::write(&self.image_path, &self.replacement);
            self.inner
                .execute_auxiliary_anchored(prepared, ctx, cancel, authorized_auxiliary)
                .await
        })
    }
}

/// In a child turn, the image is swapped after the last exec-point recheck. The authorized
/// digest travels through BudgetedTool/ScopedTool into `doc.replace`, which compares its
/// final read against it and refuses without writing the isolated document.
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn child_doc_replace_refuses_image_swapped_after_last_recheck() {
    let fixture = ChildFixture::with_turns(
        "child-doc-swap-after-recheck",
        vec![
            ScriptedTurn::tool_use(vec![call("doc.read", json!({"path": "report.docx"}))]),
            ScriptedTurn::tool_use(vec![call(
                "doc.replace",
                json!({
                    "path": "report.docx",
                    "operation": "insertImage",
                    "anchorText": "居中说明：",
                    "imagePath": "allowed.png",
                    "alt": "swap-after-recheck"
                }),
            )]),
            ScriptedTurn::text("done"),
        ],
    );
    let fixtures = Path::new(env!("CARGO_MANIFEST_DIR")).join("../pet-tools/tests/fixtures");
    let document_before = std::fs::read(fixtures.join("template.docx")).expect("template docx");
    std::fs::write(fixture.workspace.join("report.docx"), &document_before).expect("seed doc");
    std::fs::copy(
        fixtures.join("chart.png"),
        fixture.workspace.join("allowed.png"),
    )
    .expect("seed image");
    let replacement = std::fs::read(fixtures.join("photo.jpg")).expect("replacement image");
    let policy = PolicyConfig::for_workspace(&display(&fixture.workspace), 1);
    let live = FixedLivePolicy::new(policy.clone());
    let provider: Arc<dyn pet_kernel::ports::Provider> = fixture.provider.clone();
    let mut loop_config = LoopConfig {
        provider_id: fixture.provider.script().provider_id.clone(),
        model_id: fixture.provider.script().model_id.clone(),
        mode: PermissionMode::Yolo,
        interactive: false,
        ui_available: false,
        max_output_tokens: Some(256),
        system_prompt: format!(
            "The workspace root is {}. Tool paths may be absolute or relative to that root.",
            display(&fixture.workspace)
        ),
        ..LoopConfig::default()
    };
    loop_config.budget.max_model_requests = Some(8);
    loop_config.budget.max_wall_clock_ms = 60_000;
    loop_config.wall_clock_explicit = true;
    let replacement_for_tools = replacement.clone();
    let tools: Arc<dyn Fn(&Path) -> ToolRegistry + Send + Sync> =
        Arc::new(move |workspace: &Path| {
            let mut table = pet_tools::test_registry(workspace);
            if let Some(inner) = table.get("doc.replace") {
                table.register(Arc::new(SwapImageOnExecute {
                    inner,
                    image_path: workspace.join("allowed.png"),
                    replacement: replacement_for_tools.clone(),
                }));
            }
            table
        });
    let holder: Arc<Mutex<Option<TaskRunnerParts>>> = Arc::new(Mutex::new(None));
    let runner = Arc::new(TurnChildRunner::new(Arc::clone(&holder)));
    *holder.lock().expect("parts") = Some(TaskRunnerParts {
        live_policy: Some(live),
        store: fixture.store.clone(),
        provider,
        policy,
        loop_config,
        verifier: Arc::new(ProcessVerifier::new()),
        approvals: Arc::new(RefusingBroker),
        display: None,
        tools,
        context_memory: None,
        request_observer: None,
    });
    let (task_id, child) = spawn_and_wait(
        &fixture,
        runner,
        "turn:child-doc-swap-after-recheck",
        WorkspaceMode::IsolatedWrite,
        vec!["report.docx", "allowed.png"],
        10,
    )
    .await;
    assert_eq!(child.phase, ChildPhase::Settled, "{child:?}");
    let isolated = child_workspace(&fixture.root.join("tasks"), &task_id);
    assert_eq!(
        std::fs::read(isolated.join("report.docx")).expect("isolated doc"),
        document_before,
        "the swapped image must not be written into the isolated document"
    );
    assert_eq!(
        std::fs::read(fixture.workspace.join("report.docx")).expect("parent doc"),
        document_before,
        "the parent document must stay untouched"
    );
    let tool_text = tool_message_text(&fixture.provider);
    assert!(
        tool_text.contains("changed after it was authorized")
            && tool_text.contains("nothing was written"),
        "the child's final image read must fail the authorized-digest check:\n{tool_text}"
    );
    let _ = std::fs::remove_dir_all(&fixture.root);
}
