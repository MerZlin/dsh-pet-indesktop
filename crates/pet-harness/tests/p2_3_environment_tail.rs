//! P2-3 (`docs/design/FEIYU-T0-AGENT-DESIGN.md` §2.6.3): the environment line.
//!
//! The gap: a turn's prompt said where the workspace root is and nothing else — not the branch,
//! not whether the tree was dirty, not the last commit — so a model talking about a repository
//! was talking about one it could not see.
//!
//! The design constraint that decides everything else: the line goes into the **request's own
//! tail**, never into the system message. The system message is the cached prefix; a branch name
//! there is a full cache miss every time somebody commits.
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
use std::sync::Arc;

use serde_json::json;

use pet_harness::{Harness, HarnessConfig};
use pet_kernel::ports::{PermissionMode, ProviderRequest, Role};
use pet_kernel::{CancelToken, Identity};
use pet_loop::{ApprovalDecision, NullDisplay, ScriptedBroker, SharedSteering, TurnControl};
use pet_providers::{Script, ScriptedProvider, ScriptedTurn};

/// The line the harness appends. Asserted by its marker so a renamed field cannot pass silently.
const MARKER: &str = "[environment]";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-p2-3-{label}-{}-{}",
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
    assert!(
        on_deadline.is_some() && off_deadline.is_some(),
        "both requests state a deadline"
    );
    let drift = on_deadline.unwrap_or(0).abs_diff(off_deadline.unwrap_or(0));
    assert!(
        drift < 30_000,
        "the two runs' deadlines differ by {drift} ms, which is clock drift, not the switch"
    );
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

/// A read-only round does not move the line: the same bytes are re-sent.
///
/// Re-probing here would buy a subprocess and a differently-worded line for a workspace
/// nothing touched — and a line that differs without a reason is a cache miss paid for
/// nothing.
#[tokio::test(flavor = "multi_thread")]
async fn a_read_only_round_re_sends_the_same_environment_line() {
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
    let second = tail_of(&requests[1]);
    assert!(first.starts_with(MARKER), "{first}");
    assert_eq!(
        first, second,
        "a read-only round leaves the workspace alone, so the line must be byte-identical"
    );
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
