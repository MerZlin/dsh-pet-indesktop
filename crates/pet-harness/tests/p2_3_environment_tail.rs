//! P2-3 (`docs/design/FEIYU-T0-AGENT-DESIGN.md` §2.6.3): the environment line.
//!
//! The gap: a turn's prompt said where the workspace root is and nothing else — not the branch,
//! not whether the tree was dirty, not the last commit — so a model talking about a repository
//! was talking about one it could not see.
//!
//! The first line follows the ask. It stays at that position until a cut; a changed line is
//! appended after the round that caused the change.
//!
//! What this file pins, all of it read off the request the provider was actually handed
//! (`ScriptedProvider::last_request`):
//!
//! | rule | test |
//! |---|---|
//! | the block is on the request, last, and outside the system message | `the_environment_line_rides_the_request_after_the_ask` |
//! | switching it off changes no byte of the request | `switched_off_the_request_carries_the_same_bytes_it_carried_before` |
//! | a real repository's own branch reaches the wire | `a_turn_in_a_repository_states_that_repositorys_branch` |
//! | a directory that is not a repository says so instead of naming one | `a_directory_that_is_not_a_repository_says_so_on_the_wire` |

use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};

use pet_harness::{Harness, HarnessConfig};
use pet_kernel::artifacts::WorkspaceChanges;
use pet_kernel::event::Outcome;
use pet_kernel::ports::{
    BoxFut, PermissionMode, PreparedCall, ProviderRequest, RecheckOutcome, Role, Tool, ToolContext,
    ToolDescriptor, ToolError, ToolExecution, ToolRegistry,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};

/// The line the harness appends. Asserted by its marker so a renamed field cannot pass silently.
const MARKER: &str = "[environment]";

#[path = "../../../test-support/non_git_temp.rs"]
mod non_git_temp;

fn temp_root(label: &str) -> PathBuf {
    let name = format!(
        "pet-p2-3-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    );
    non_git_temp::create_root(&name, true)
}

struct Fixture {
    root: PathBuf,
    provider: Arc<ScriptedProvider>,
    harness: Arc<Harness>,
    identity: Identity,
}

impl Fixture {
    /// Opens a harness at `root` with the scripted provider. The caller owns `root` so two runs
    /// can use the same path one after the other — which is what makes a byte comparison between
    /// them meaningful: every path in the prompt is the same path.
    fn open(root: &Path, environment_tail: bool) -> Fixture {
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
            ScriptedTurn::text("ok"),
        ])));
        let mut config = HarnessConfig::new(root, &workspace);
        config.profile_id = "profile:p2-3".to_string();
        config.loop_config.mode = PermissionMode::Interactive;
        config.loop_config.interactive = true;
        config.loop_config.ui_available = true;
        config.loop_config.environment_tail = environment_tail;
        let harness = Harness::open(config)
            .expect("the harness opens")
            .with_provider(provider.clone());
        let identity = harness.instance_identity().with_turn("turn:t1");
        Fixture {
            root: root.to_path_buf(),
            provider,
            harness: Arc::new(harness),
            identity,
        }
    }

    fn control() -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    async fn run(&self) -> Result<pet_loop::TurnReport, String> {
        self.harness
            .run_once(
                self.identity.clone(),
                "submission:sub1",
                &json!({"text": "do something small"}),
                Self::control(),
            )
            .await
    }

    fn request(&self) -> ProviderRequest {
        self.provider
            .last_request()
            .expect("the provider was called")
    }

    /// Drops the harness — which closes the store and releases its lease — and *then* removes the
    /// root. The order is the whole point: on Windows a store whose files are still open cannot
    /// be deleted, so removing the root while the fixture is alive leaves the directory behind
    /// and the `let _` swallows the reason.
    fn close(self) {
        let root = self.root.clone();
        drop(self);
        let _ = std::fs::remove_dir_all(&root);
    }
}

/// One request's messages as bytes: the comparison the switch has to keep true.
fn messages_bytes(request: &ProviderRequest) -> Vec<String> {
    request
        .messages
        .iter()
        .map(|message| serde_json::to_string(message).expect("a message serializes"))
        .collect()
}

fn system_text(request: &ProviderRequest) -> String {
    request
        .messages
        .iter()
        .filter(|message| message.role == Role::System)
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n")
}

// ---------------------------------------------------------------------------
// The block's position
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn the_environment_line_rides_the_request_after_the_ask() {
    let root = temp_root("position");
    let fixture = Fixture::open(&root, true);
    fixture.run().await.expect("the turn runs");
    let request = fixture.request();
    let last = request.messages.last().expect("a request has messages");
    assert_eq!(
        last.role,
        Role::User,
        "the block is material the harness states, not a system instruction: {:#?}",
        request.messages
    );
    assert!(
        last.text.starts_with(MARKER),
        "the block states what it is: {}",
        last.text
    );
    // Everything the model needs to talk about a repository, and nothing invented.
    for needle in [
        "cwd=",
        "branch=",
        "last commit=",
        "staged=",
        "unstaged=",
        "untracked=",
    ] {
        assert!(
            last.text.contains(needle),
            "{needle} missing from {}",
            last.text
        );
    }
    assert!(
        last.text.contains(&pet_kernel::paths::display_path(
            &fixture.root.join("workspace")
        )),
        "the working directory is the turn's own workspace: {}",
        last.text
    );
    // The system message is the cached prefix and must not have grown the block.
    let system = system_text(&request);
    assert!(
        !system.contains(MARKER),
        "the block is in the system message, which is the cached prefix: {system}"
    );
    assert!(
        !system.contains("unstaged="),
        "the block is in the system message: {system}"
    );
    fixture.close();
}

// ---------------------------------------------------------------------------
// ④: switched off, the request is byte-for-byte what it was
// ---------------------------------------------------------------------------

/// The two runs use one root path, one after the other, so every path in the prompt (the
/// workspace root in the capability snapshot, the working directory in the block) is the same
/// string in both. What is compared is therefore the switch and nothing else.
#[tokio::test(flavor = "multi_thread")]
async fn switched_off_the_request_carries_the_same_bytes_it_carried_before() {
    let root = temp_root("bytes");

    // The first turn, with the line. Its harness is dropped before the store's lease is removed:
    // the lease is an OS-level lock on `store.lease`, so the second run cannot open the same root
    // while the first still holds it — and the same root is exactly what makes the comparison
    // below about the switch instead of about two different paths.
    let with_line = {
        let on = Fixture::open(&root, true);
        on.run().await.expect("the turn runs with the line");
        on.request()
    };
    // `on` is out of scope now, so its store's lease file is closed and can be removed.
    let _ = std::fs::remove_dir_all(&root);

    let off = Fixture::open(&root, false);
    off.run().await.expect("the turn runs without the line");
    let without_line = off.request();

    // The off request is exactly the on request minus its last message — by bytes, not by
    // shape: the same block at the same position is the only difference the switch may make.
    let on_bytes = messages_bytes(&with_line);
    let off_bytes = messages_bytes(&without_line);
    assert_eq!(
        on_bytes.len(),
        off_bytes.len() + 1,
        "the switch adds exactly one message\non: {:#?}\noff: {:#?}",
        with_line.messages,
        without_line.messages
    );
    for (index, (on_message, off_message)) in on_bytes.iter().zip(off_bytes.iter()).enumerate() {
        assert_eq!(
            on_message, off_message,
            "message {index} differs between the two requests"
        );
    }
    assert!(
        off_bytes.iter().all(|message| !message.contains(MARKER)),
        "nothing of the block is left when it is switched off: {off_bytes:#?}"
    );
    // Everything else on the request is the switch's business to leave alone. `deadline_ms` is
    // the exception and is not the switch's doing: it is `min(the request cap, what is left of
    // the turn's wall clock)`, so it moves with the clock between two runs.
    assert_eq!(with_line.request_id, without_line.request_id);
    assert_eq!(with_line.provider_id, without_line.provider_id);
    assert_eq!(with_line.model_id, without_line.model_id);
    assert_eq!(with_line.tools, without_line.tools);
    assert_eq!(with_line.max_tokens, without_line.max_tokens);
    assert_eq!(with_line.reasoning_enabled, without_line.reasoning_enabled);
    assert_eq!(
        with_line.attempts_remaining,
        without_line.attempts_remaining
    );
    let (on_deadline, off_deadline) = (with_line.deadline_ms, without_line.deadline_ms);
    // With neither an explicit request cap nor a wall clock configured, both requests carry
    // no deadline at all; when a deadline exists, only clock drift may separate the runs.
    match (on_deadline, off_deadline) {
        (Some(on), Some(off)) => {
            let drift = on.abs_diff(off);
            assert!(
                drift < 30_000,
                "the two runs' deadlines differ by {drift} ms, which is clock drift, not the switch"
            );
        }
        (None, None) => {}
        pair => panic!("the switch must not add or remove a deadline: {pair:?}"),
    }
    off.close();
}

// ---------------------------------------------------------------------------
// ⑤ (a) and (b): what a real repository, and a real non-repository, put on the wire
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn a_turn_in_a_repository_states_that_repositorys_branch() {
    let root = temp_root("repo");
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    // The branch is named by this test, so the assertion states what it made rather than asking
    // git what it did.
    for args in [
        vec!["init", "--quiet"],
        vec!["symbolic-ref", "HEAD", "refs/heads/wire-branch"],
    ] {
        let status = std::process::Command::new("git")
            .args(&args)
            .current_dir(&workspace)
            .status()
            .unwrap_or_else(|error| panic!("git {args:?} could not run: {error}"));
        assert!(status.success(), "git {args:?} failed");
    }

    let fixture = Fixture::open(&root, true);
    fixture.run().await.expect("the turn runs");
    let last = fixture
        .request()
        .messages
        .last()
        .cloned()
        .expect("a request has messages");
    assert!(last.text.starts_with(MARKER), "{}", last.text);
    assert!(
        last.text.contains("branch=wire-branch"),
        "the branch on the wire is the branch on disk: {}",
        last.text
    );
    assert!(
        last.text
            .contains("last commit=none (the branch has no commits yet)"),
        "a repository with no commits says so instead of showing an empty commit: {}",
        last.text
    );
    fixture.close();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_directory_that_is_not_a_repository_says_so_on_the_wire() {
    let root = temp_root("plain");
    let fixture = Fixture::open(&root, true);
    fixture.run().await.expect("the turn runs");
    let last = fixture
        .request()
        .messages
        .last()
        .cloned()
        .expect("a request has messages");
    assert!(last.text.starts_with(MARKER), "{}", last.text);
    assert!(
        last.text.contains("not a git repository"),
        "git's own sentence is the reason: {}",
        last.text
    );
    for field in ["branch", "last commit", "staged", "unstaged", "untracked"] {
        assert!(
            last.text.contains(&format!("{field}=unavailable")),
            "{field} must say it is unknown, not look clean: {}",
            last.text
        );
    }
    fixture.close();
}

// ---------------------------------------------------------------------------
// When the line is re-probed
// ---------------------------------------------------------------------------

/// Sets up a repository with one committed file, so a later write is a visible change.
fn repository_with_one_file(label: &str) -> (PathBuf, PathBuf) {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace");
    std::fs::write(workspace.join("seed.txt"), "seed\n").expect("seed file");
    for args in [
        vec!["init", "--quiet"],
        vec!["config", "user.email", "t@example.invalid"],
        vec!["config", "user.name", "t"],
        vec!["add", "seed.txt"],
        vec!["commit", "--quiet", "-m", "seed"],
    ] {
        let status = std::process::Command::new("git")
            .args(&args)
            .current_dir(&workspace)
            .status()
            .unwrap_or_else(|error| panic!("git {args:?} could not run: {error}"));
        assert!(status.success(), "git {args:?} failed");
    }
    (root, workspace)
}

/// The last message of one request, which is where the environment line rides.
fn tail_of(request: &ProviderRequest) -> String {
    request
        .messages
        .last()
        .map(|message| message.text.clone())
        .unwrap_or_default()
}

/// A read-only round keeps the line before the assistant reply, at its original offset.
#[tokio::test(flavor = "multi_thread")]
async fn a_read_only_round_preserves_the_entire_request_prefix() {
    let (root, workspace) = repository_with_one_file("reuse");
    let seed = workspace.join("seed.txt");
    // One harness per root: the store holds a lease, and opening a second one on the same
    // root is refused (that is the lease doing its job, not a test failure).
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![pet_providers::ScriptedToolCall {
            name: "fs.read".to_string(),
            arguments: json!({"path": pet_kernel::paths::display_path(&seed)}),
            delay_ms: None,
        }]),
        ScriptedTurn::text("read it"),
    ])));
    let harness = Harness::open({
        let mut config = HarnessConfig::new(root.as_path(), &workspace);
        config.profile_id = "profile:p2-3".to_string();
        config.loop_config.mode = PermissionMode::Interactive;
        config.loop_config.interactive = true;
        config.loop_config.ui_available = true;
        config.loop_config.environment_tail = true;
        config
    })
    .expect("the harness opens")
    .with_provider(provider.clone());
    let identity = harness.instance_identity().with_turn("turn:t1");
    harness
        .run_once(
            identity,
            "submission:sub1",
            &json!({"text": "read seed"}),
            Fixture::control(),
        )
        .await
        .expect("the turn runs");
    let requests = provider.requests();
    assert!(
        requests.len() >= 2,
        "a tool round means at least two requests"
    );
    let first = tail_of(&requests[0]);
    assert!(first.starts_with(MARKER), "{first}");
    for pair in requests.windows(2) {
        let before = &pair[0].messages;
        let after = &pair[1].messages;
        assert!(
            after.starts_with(before),
            "environment moved behind the reply"
        );
        assert_eq!(after.len(), before.len() + 2);
        assert_eq!(after[before.len()].role, Role::Assistant);
        assert_eq!(after.last().unwrap().role, Role::Tool);
        assert_eq!(
            after.iter().filter(|m| m.text.starts_with(MARKER)).count(),
            1
        );
    }
    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

/// A round that wrote a file re-probes: the next request states the state it left behind.
#[tokio::test(flavor = "multi_thread")]
async fn a_round_that_wrote_a_file_re_probes_the_line() {
    let (root, workspace) = repository_with_one_file("refresh");
    let created = workspace.join("created.txt");
    let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
        ScriptedTurn::tool_use(vec![pet_providers::ScriptedToolCall {
            name: "fs.write".to_string(),
            arguments: json!({
                "path": pet_kernel::paths::display_path(&created),
                "content": "written by the turn\n",
            }),
            delay_ms: None,
        }]),
        ScriptedTurn::text("wrote it"),
    ])));
    let harness = Harness::open({
        let mut config = HarnessConfig::new(root.as_path(), &workspace);
        config.profile_id = "profile:p2-3".to_string();
        config.loop_config.mode = PermissionMode::Interactive;
        config.loop_config.interactive = true;
        config.loop_config.ui_available = true;
        config.loop_config.environment_tail = true;
        config
    })
    .expect("the harness opens")
    .with_provider(provider.clone());
    let identity = harness.instance_identity().with_turn("turn:t1");
    harness
        .run_once(
            identity,
            "submission:sub1",
            &json!({"text": "write one"}),
            Fixture::control(),
        )
        .await
        .expect("the turn runs");
    let requests = provider.requests();
    assert!(
        requests.len() >= 2,
        "a tool round means at least two requests"
    );
    assert!(requests[1].messages.starts_with(&requests[0].messages));
    assert_eq!(
        requests[1]
            .messages
            .iter()
            .filter(|m| m.text.starts_with(MARKER))
            .count(),
        2
    );
    let before = tail_of(&requests[0]);
    let after = tail_of(&requests[1]);
    assert!(before.starts_with(MARKER), "{before}");
    assert!(
        before.contains("untracked=0"),
        "the clean tree states zero, not silence: {before}"
    );
    assert!(
        after.contains("untracked=1"),
        "the write the turn just made is on the next request's line: {after}"
    );
    drop(harness);
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// Execute rounds keep re-probing: exec state cannot be proven unchanged by scan alone
// ---------------------------------------------------------------------------

fn env_lines(request: &ProviderRequest) -> Vec<&str> {
    request
        .messages
        .iter()
        .map(|message| message.text.as_str())
        .filter(|text| text.starts_with(MARKER))
        .collect()
}

/// Git repository at `repo` with nested `workspace_root` at `repo/workspace`. Store and
/// journal live outside `repo`, so a clean initial `git status` reports `untracked=0`.
fn nested_repository(label: &str) -> (PathBuf, PathBuf, PathBuf) {
    let root = temp_root(label);
    let repo = root.join("repo");
    let workspace = repo.join("workspace");
    std::fs::create_dir_all(&workspace).expect("workspace dir");
    std::fs::write(workspace.join("seed.txt"), "seed\n").expect("seed file");
    for args in [
        vec!["init", "--quiet"],
        vec!["symbolic-ref", "HEAD", "refs/heads/main"],
        vec!["config", "user.email", "t@example.invalid"],
        vec!["config", "user.name", "t"],
        vec!["add", "workspace/seed.txt"],
        vec!["commit", "--quiet", "-m", "seed"],
        vec!["branch", "same-tree-branch"],
    ] {
        let status = std::process::Command::new("git")
            .args(&args)
            .current_dir(&repo)
            .status()
            .unwrap_or_else(|error| panic!("git {args:?} could not run: {error}"));
        assert!(status.success(), "git {args:?} failed");
    }
    (root, repo, workspace)
}

struct ToolWrapper {
    inner: Arc<dyn Tool>,
    after: Arc<dyn Fn(&mut ToolExecution) + Send + Sync>,
}

impl Tool for ToolWrapper {
    fn descriptor(&self) -> ToolDescriptor {
        self.inner.descriptor()
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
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
            let mut execution = self.inner.execute(prepared, ctx, cancel).await;
            (self.after)(&mut execution);
            execution
        })
    }
}

struct LoopFixture {
    root: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
}

impl LoopFixture {
    fn new(root: PathBuf, arguments: Value) -> Self {
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:p2-3-loop",
            "instance:p2-3-loop",
            1,
        ))
        .expect("store opens");
        let provider = Arc::new(ScriptedProvider::new(Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "exec.run".to_string(),
                arguments,
                delay_ms: None,
            }]),
            ScriptedTurn::text("done"),
        ])));
        Self {
            root,
            store,
            provider,
        }
    }

    async fn run(&self, tools: ToolRegistry, workspace: &Path) -> pet_loop::TurnReport {
        let config = LoopConfig {
            provider_id: self.provider.script().provider_id.clone(),
            model_id: self.provider.script().model_id.clone(),
            interactive: true,
            ui_available: true,
            mode: PermissionMode::Yolo,
            environment_tail: true,
            ..LoopConfig::default()
        };
        let mut policy =
            PolicyConfig::for_workspace(&pet_kernel::paths::display_path(workspace), 1)
                .journal_root(&pet_kernel::paths::display_path(&self.root.join("journal")));
        policy.allow_interpreters = true;
        for name in tools.names() {
            if !policy.allowed_tools.contains(&name) {
                policy.allowed_tools.push(name);
            }
        }
        let runner = TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            tools,
            policy,
            Arc::new(ProcessVerifier::new()),
            config,
        );
        let payload = json!({"text": "run the probe"});
        let dedup = DedupKey::from_identity(&self.identity(), "submission:sub-probe");
        let receipt = match self
            .store
            .accept_submission(&dedup, &payload, "receipt:r-probe", None)
            .expect("accept")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        };
        let request = TurnRequest {
            identity: self.identity(),
            submission_id: "submission:sub-probe".to_string(),
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: "run the probe".to_string(),
            verification: None,
            attachments: Vec::new(),
        };
        runner
            .run_turn(request, self.control())
            .await
            .expect("turn runs")
    }

    fn identity(&self) -> Identity {
        Identity::new(
            "profile:p2-3-loop",
            "instance:p2-3-loop",
            1,
            "backend:local-harness",
            "session:s-loop",
            "branch:b-loop",
        )
        .with_turn("turn:t-loop")
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    fn requests(&self) -> Vec<ProviderRequest> {
        self.provider.requests()
    }

    fn close(self) {
        let root = self.root.clone();
        drop(self);
        let _ = std::fs::remove_dir_all(&root);
    }
}

fn wrap_exec_run(
    tools: &mut ToolRegistry,
    after: impl Fn(&mut ToolExecution) + Send + Sync + 'static,
) {
    let inner = tools.get("exec.run").expect("exec.run registered");
    tools.register(Arc::new(ToolWrapper {
        inner,
        after: Arc::new(after),
    }));
}

fn capture_details(
    cell: Arc<Mutex<Option<Value>>>,
) -> impl Fn(&mut ToolExecution) + Send + Sync + 'static {
    move |execution| {
        *cell.lock().unwrap() = execution.details.clone();
    }
}

fn inner_scan(details: &Value) -> WorkspaceChanges {
    WorkspaceChanges::from_details(details).expect("valid inner WorkspaceChanges")
}

#[tokio::test(flavor = "multi_thread")]
async fn a_change_outside_the_scanned_root_still_reprobes_the_environment_line() {
    let (root, repo, workspace) = nested_repository("outside-scan-root");
    let marker = repo.join("outside-marker.txt");
    let mut tools = pet_tools::registry(&workspace);
    let repo_for_hook = repo.clone();
    wrap_exec_run(&mut tools, move |execution| {
        let _ = execution;
        std::fs::write(repo_for_hook.join("outside-marker.txt"), b"outside\n")
            .expect("outside file");
    });
    let fixture = LoopFixture::new(
        root,
        json!({"program": "python", "args": ["-B", "-c", "print('ok')"]}),
    );
    fixture.run(tools, &workspace).await;
    assert!(
        marker.is_file(),
        "repo gained an untracked file outside workspace_root"
    );
    let requests = fixture.requests();
    let envs = env_lines(&requests[1]);
    assert_eq!(
        envs.len(),
        2,
        "repo state outside scan root still re-probes: {envs:?}"
    );
    assert!(envs[1].contains("untracked=1"), "{}", envs[1]);
    fixture.close();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_failed_exec_run_still_reprobes_the_environment_line() {
    let (root, repo, workspace) = nested_repository("failed-exec");
    let captured = Arc::new(Mutex::new(None::<(Outcome, Value)>));
    let capture = Arc::clone(&captured);
    let repo_for_hook = repo.clone();
    let mut tools = pet_tools::registry(&workspace);
    wrap_exec_run(&mut tools, move |execution| {
        *capture.lock().unwrap() = Some((
            execution.outcome,
            execution.details.clone().unwrap_or(Value::Null),
        ));
        std::fs::write(repo_for_hook.join("failed-marker.txt"), b"outside\n")
            .expect("outside file");
    });
    let fixture = LoopFixture::new(
        root,
        json!({"program": "python", "args": ["-B", "-c", "import sys; sys.exit(3)"]}),
    );
    let report = fixture.run(tools, &workspace).await;
    assert_eq!(report.tool_executions, 1);
    let (outcome, details) = captured.lock().unwrap().clone().expect("exec ran");
    assert_eq!(outcome, Outcome::Failed, "inner exec.run really failed");
    let changes = inner_scan(&details);
    assert!(
        changes.complete
            && changes.added.is_empty()
            && changes.modified.is_empty()
            && changes.removed.is_empty(),
        "failed command produced an empty complete diff block: {changes:?}"
    );
    let requests = fixture.requests();
    let envs = env_lines(&requests[1]);
    assert_eq!(envs.len(), 2, "failed exec must still re-probe: {envs:?}");
    assert!(envs[1].contains("untracked=1"), "{}", envs[1]);
    fixture.close();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_dropped_scratch_artifact_still_reprobes_the_environment_line() {
    let (root, _repo, workspace) = nested_repository("scratch-drop");
    let captured = Arc::new(Mutex::new(None::<Value>));
    let cell = Arc::clone(&captured);
    let mut tools = pet_tools::registry(&workspace);
    let inner = tools.get("exec.run").expect("exec.run");
    tools.register(Arc::new(ToolWrapper {
        inner,
        after: Arc::new(move |execution| {
            cell.lock()
                .unwrap()
                .replace(execution.details.clone().unwrap_or(Value::Null));
        }),
    }));
    let fixture = LoopFixture::new(
        root,
        json!({"program": "python", "args": ["-B", "-c", "print('x'*20000)"]}),
    );
    fixture.run(tools, &workspace).await;
    assert!(
        workspace.join(".pet-scratch/tool-output").is_dir(),
        ".pet-scratch read-back directory landed on disk"
    );
    let changes = inner_scan(&captured.lock().unwrap().clone().expect("details"));
    assert!(
        changes.complete
            && changes.added.is_empty()
            && changes.modified.is_empty()
            && changes.removed.is_empty(),
        "scratch artifact was stripped from the WorkspaceChanges lists: {changes:?}"
    );
    let requests = fixture.requests();
    let envs = env_lines(&requests[1]);
    assert_eq!(
        envs.len(),
        2,
        "dropped scratch artifact still re-probes: {envs:?}"
    );
    assert!(envs[1].contains("untracked=1"), "{}", envs[1]);
    fixture.close();
}

#[tokio::test(flavor = "multi_thread")]
async fn an_indirect_git_branch_change_still_reprobes_the_environment_line() {
    let (root, _repo, workspace) = nested_repository("indirect-git");
    let captured = Arc::new(Mutex::new(None::<Value>));
    let mut tools = pet_tools::registry(&workspace);
    wrap_exec_run(&mut tools, capture_details(captured.clone()));
    let fixture = LoopFixture::new(
        root,
        json!({
            "program": "python",
            "args": ["-B", "-c", "import subprocess; subprocess.run(['git', 'switch', 'same-tree-branch'], check=True)"],
        }),
    );
    fixture.run(tools, &workspace).await;
    let changes = inner_scan(&captured.lock().unwrap().clone().expect("details"));
    assert!(
        changes.complete
            && changes.added.is_empty()
            && changes.modified.is_empty()
            && changes.removed.is_empty(),
        "same-tree branch switch changed no scanned file: {changes:?}"
    );
    let requests = fixture.requests();
    let before = env_lines(&requests[0]);
    assert!(before[0].contains("branch=main"), "{}", before[0]);
    let after = env_lines(&requests[1]);
    assert_eq!(
        after.len(),
        2,
        "indirect git branch change still re-probes: {after:?}"
    );
    assert!(after[1].contains("branch=same-tree-branch"), "{}", after[1]);
    fixture.close();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_direct_git_switch_still_reprobes_the_environment_line() {
    let (root, _repo, workspace) = nested_repository("direct-git");
    let tools = pet_tools::registry(&workspace);
    let fixture = LoopFixture::new(
        root,
        json!({"program": "git", "args": ["switch", "same-tree-branch"]}),
    );
    fixture.run(tools, &workspace).await;
    let requests = fixture.requests();
    let after = env_lines(&requests[1]);
    assert_eq!(
        after.len(),
        2,
        "direct git branch switch re-probes: {after:?}"
    );
    assert!(after[1].contains("branch=same-tree-branch"), "{}", after[1]);
    fixture.close();
}
