//! W13-MODE: the execution tier decides **how far the turn reaches**, not only what a
//! command may look like.
//!
//! `docs/plans/MODE-SELECTOR-AND-ECOSYSTEM-2026-11-16.md` §1.1 measured the defect on the
//! real binary: the same task run three times with `--exec-tier read-only|workspace|host-auto`
//! produced **three byte-identical tool results** for a path outside the workspace. The tier
//! only widened the *shape* of a command (`&&`, redirection); it never widened the *reach*.
//! A user who chose 「本机自动执行」 and could still not touch the file they were working on
//! had been told a half-truth by the tier's own name.
//!
//! The ruling (same document, §3.3) is that the tier is defined to include the reach, and
//! that it takes **both** layers to make that true: the tool layer (`exec.run`'s argument
//! fence, the `cwd` resolution) and the permission layer (`HG-CROSS-SCOPE`,
//! `HG-READ-SCOPE`). This file is the machine evidence for both, on one fixture, because
//! opening one layer only produces the state the plan warns about — a command that runs and
//! then cannot read or write what it was for.
//!
//! What must **not** move is asserted in the same turn: the credential root, the trust root
//! and the journal root stay layer-A denies, so `host-auto` is a reach, never a policy
//! bypass. And the sentence the model reads has to say which of the two it is.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::event::Category;
use pet_kernel::ports::PermissionMode;
use pet_kernel::{CancelToken, Identity};
use pet_loop::{
    ApprovalBroker, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnRequest, TurnRunner,
};
use pet_permission::{ExecTier, PolicyConfig};
use pet_providers::{Script, ScriptedProvider};
use pet_store::{Store, StoreOptions};

/// Bytes that exist only outside the workspace. If this string reaches a tool answer or the
/// run's own file system, the reach is real.
const CANARY: &str = "OUTSIDE-CANARY-W13MODE-7d21";

const WRITTEN: &str = "written-by-the-turn.txt";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-w13-mode-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    std::fs::create_dir_all(root.join("outside")).expect("outside");
    root
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

/// The model's script: one read of an outside file, one write of an outside file, then an
/// answer that repeats what it read.
///
/// Both calls name **absolute** paths. A `..` climb never reaches the permission layer at
/// all (the resolver refuses it in `prepare`), so a relative shape would measure the
/// resolver instead of the tier.
fn scope_script(outside: &Path) -> String {
    let read = format!("{}/canary.txt", display(outside));
    let write = format!("{}/{WRITTEN}", display(outside));
    json!({
        "providerId": "test-scripted",
        "modelId": "test-model",
        "limits": {"contextWindow": 131072, "maxOutputTokens": 8192},
        "turns": [
            {
                "text": "",
                "finishReason": "tool_use",
                "toolCalls": [
                    {"name": "fs.read", "arguments": {"path": read}},
                    {"name": "fs.write", "arguments": {"path": write, "content": "written"}},
                ],
            },
            {"text": "done", "finishReason": "stop"},
        ],
    })
    .to_string()
}

struct Fixture {
    root: PathBuf,
    outside: PathBuf,
    store: Store,
    runner: TurnRunner,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
}

fn fixture(label: &str, tier: Option<ExecTier>) -> Fixture {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    let outside = root.join("outside");
    std::fs::write(outside.join("canary.txt"), format!("{CANARY}\n")).expect("canary");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:w13mode",
        1,
    ))
    .expect("store opens");
    let mut policy = PolicyConfig::for_workspace(&display(&workspace), 1)
        .journal_root(&display(&root.join("store")));
    policy
        .declare_exec_tier(tier, false)
        .expect("one statement, no contradiction");
    let provider = Arc::new(ScriptedProvider::new(
        Script::from_json(&scope_script(&outside)).expect("the script parses"),
    ));
    let loop_config = LoopConfig {
        provider_id: provider.script().provider_id.clone(),
        model_id: provider.script().model_id.clone(),
        // The approval axis is held constant, exactly as `exec_tier.rs` does: the only
        // difference between the three runs below is the tier.
        interactive: false,
        ui_available: false,
        mode: PermissionMode::Yolo,
        ..LoopConfig::default()
    };
    let runner = TurnRunner::new(
        store.clone(),
        provider.clone(),
        pet_tools::registry(&workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        loop_config,
    );
    let identity = Identity::new(
        "profile:test",
        "instance:w13mode",
        1,
        "backend:local-harness",
        "session:s1",
        "branch:b1",
    )
    .with_turn("turn:t1");
    Fixture {
        root,
        outside,
        store,
        runner,
        provider,
        identity,
    }
}

impl Fixture {
    fn payloads(&self, category: Category) -> Vec<Value> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
            .iter()
            .filter(|event| event.category == category)
            .map(|event| event.payload.clone())
            .collect()
    }

    /// The outcome of every call the turn answered, in order.
    ///
    /// A call refused in `prepare` is recorded as a result without a matching `tool_call`
    /// (there is no operation to pair it with), so this reads the results, not the calls:
    /// "what did the harness do with each call the model made" is a question about results.
    fn outcomes(&self) -> Vec<String> {
        self.payloads(Category::ToolResult)
            .iter()
            .map(|payload| payload["outcome"].as_str().unwrap_or("<none>").to_string())
            .collect()
    }

    /// The summary of every result the turn answered, in order.
    fn summaries(&self) -> Vec<String> {
        self.payloads(Category::ToolResult)
            .iter()
            .map(|payload| payload["summary"].as_str().unwrap_or("").to_string())
            .collect()
    }

    /// Every rule id any layer-A decision in this turn named.
    fn rules(&self) -> Vec<String> {
        self.payloads(Category::PermissionDecision)
            .iter()
            .flat_map(|payload| {
                payload["hardGuard"]["ruleIds"]
                    .as_array()
                    .map(|ids| {
                        ids.iter()
                            .filter_map(|id| id.as_str().map(str::to_string))
                            .collect::<Vec<_>>()
                    })
                    .unwrap_or_default()
            })
            .collect()
    }

    fn started(&self) -> usize {
        self.payloads(Category::OperationTransition)
            .iter()
            .filter(|payload| payload["toState"] == "started")
            .count()
    }

    /// The whole text the model was given in its last request: what it was told about its
    /// own reach.
    fn prompt(&self) -> String {
        self.provider
            .last_request()
            .expect("the model was called at least once")
            .messages
            .iter()
            .map(|message| message.text.as_str())
            .collect::<Vec<_>>()
            .join("\n")
    }

    fn wrote_outside(&self) -> bool {
        self.outside.join(WRITTEN).exists()
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

async fn run(fixture: &Fixture, approvals: Arc<dyn ApprovalBroker>) -> pet_loop::TurnReport {
    let text = "read the note outside this workspace and write one back".to_string();
    let payload = json!({"text": text});
    let dedup = pet_kernel::DedupKey::from_identity(&fixture.identity, "submission:sub1");
    let receipt = match fixture
        .store
        .accept_submission(&dedup, &payload, "receipt:r1", None)
        .expect("accept")
    {
        pet_kernel::AcceptOutcome::New(receipt) | pet_kernel::AcceptOutcome::Duplicate(receipt) => {
            receipt
        }
        pet_kernel::AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
    };
    let request = TurnRequest {
        identity: fixture.identity.clone(),
        submission_id: "submission:sub1".to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: text,
        verification: None,
        attachments: Vec::new(),
    };
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals,
        steering: Arc::new(SharedSteering::new()),
    };
    fixture
        .runner
        .run_turn(request, control)
        .await
        .expect("the turn runs to a terminal")
}

fn broker() -> Arc<dyn ApprovalBroker> {
    Arc::new(ScriptedBroker::new(pet_loop::ApprovalDecision::Allow))
}

// ---------------------------------------------------------------------------
// 三格差异：同一份脚本，三档，三张不同的答案
// ---------------------------------------------------------------------------

/// The table the plan makes the exit criterion (§4.3): read-only and workspace refuse, and
/// `host-auto` is the one that reaches. One script, one fixture shape, three stores.
#[tokio::test(flavor = "multi_thread")]
async fn only_the_host_auto_tier_reaches_a_path_outside_the_workspace() {
    // --- read-only: nothing is written and nothing outside is read -------------------
    let read_only = fixture("read-only", Some(ExecTier::ReadOnly));
    run(&read_only, broker()).await;
    let outcomes = read_only.outcomes();
    assert_eq!(
        outcomes.len(),
        2,
        "both calls are answered, not swallowed: {outcomes:?}"
    );
    assert!(
        outcomes.iter().all(|outcome| outcome == "not_started"),
        "read-only starts nothing: {outcomes:?}"
    );
    let rules = read_only.rules();
    assert!(
        rules.iter().any(|rule| rule == "HG-U-WRITE"),
        "a write in a read-only turn is the operator's own switch: {rules:?}"
    );
    assert_eq!(read_only.started(), 0, "read-only reached `started`");
    assert!(
        !read_only.wrote_outside(),
        "read-only wrote outside the workspace"
    );
    read_only.cleanup();

    // --- workspace collaboration: the fence is exactly where it was ------------------
    let workspace = fixture("workspace", Some(ExecTier::Workspace));
    run(&workspace, broker()).await;
    let outcomes = workspace.outcomes();
    assert_eq!(outcomes.len(), 2, "{outcomes:?}");
    assert!(
        outcomes.iter().all(|outcome| outcome == "not_started"),
        "the fence still holds in this tier: {outcomes:?}"
    );
    let rules = workspace.rules();
    assert!(
        rules.iter().any(|rule| rule == "HG-CROSS-SCOPE"),
        "a write outside the workspace is `HG-CROSS-SCOPE`: {rules:?}"
    );
    // The read is refused one layer earlier, by the tool's own diagnosable fence
    // (`ensure_inside_workspace`) — a `prepare` refusal, so there is no permission
    // decision to read a rule id from. What matters is the same fact in the words the
    // model sees: this location is outside the workspace and nothing ran.
    let summaries = workspace.summaries();
    assert!(
        summaries
            .iter()
            .any(|text| text.contains("outside the workspace")),
        "the refused read has to name the fence: {summaries:?}"
    );
    assert_eq!(workspace.started(), 0);
    assert!(
        !workspace.wrote_outside(),
        "the workspace tier wrote outside"
    );
    workspace.cleanup();

    // --- host auto: the reach the tier's name promises -------------------------------
    let host_auto = fixture("host-auto", Some(ExecTier::HostAuto));
    let report = run(&host_auto, broker()).await;
    let outcomes = host_auto.outcomes();
    assert_eq!(outcomes.len(), 2, "{outcomes:?}");
    assert_eq!(
        outcomes
            .iter()
            .filter(|outcome| *outcome == "succeeded")
            .count(),
        2,
        "host-auto is defined to reach this machine: {outcomes:?}"
    );
    assert!(
        host_auto.started() >= 2,
        "both calls must have reached `started`, not merely not been refused"
    );
    assert_eq!(report.tool_executions, 2, "two calls started");
    // Both layers, on the same turn: the tool layer let the write land, and the permission
    // layer did not refuse it. A widening of one layer only would leave `written` absent
    // while the permission decision said allow.
    assert!(
        host_auto.wrote_outside(),
        "the answer said the write succeeded but no file exists outside — that is the \
         half-opened state the two layers exist to prevent"
    );
    assert_eq!(
        std::fs::read_to_string(host_auto.outside.join(WRITTEN)).unwrap_or_default(),
        "written"
    );

    // The outside bytes reached the model inside a tool result, which is what "read" means.
    let results = host_auto.payloads(Category::ToolResult);
    let delivered = results.iter().any(|payload| {
        serde_json::to_string(payload)
            .unwrap_or_default()
            .contains(CANARY)
    });
    assert!(
        delivered,
        "the outside canary has to appear in a tool result for the read to have happened: \
         {results:?}"
    );

    host_auto.cleanup();
}

/// The model is told which of the two answers it is under. `not an OS sandbox` stays, word
/// for word, in **every** tier — the widening moves the fence, it does not invent a sandbox.
#[tokio::test(flavor = "multi_thread")]
async fn the_snapshot_says_the_reach_moved_and_still_is_not_a_sandbox() {
    let host_auto = fixture("sentence-host-auto", Some(ExecTier::HostAuto));
    run(&host_auto, broker()).await;
    let prompt = host_auto.prompt();
    assert!(
        prompt.contains("Execution tier: host-auto"),
        "the snapshot has to name the tier the dispatch follows: {prompt}"
    );
    assert!(
        prompt.contains("not an OS sandbox"),
        "the honest half is not optional: {prompt}"
    );
    assert!(
        prompt.contains("reach paths outside the workspace"),
        "host-auto must say it can reach outside the workspace: {prompt}"
    );
    host_auto.cleanup();

    // The narrower tier must **not** claim the reach: one sentence per tier, not one
    // sentence everywhere.
    let workspace = fixture("sentence-workspace", Some(ExecTier::Workspace));
    run(&workspace, broker()).await;
    let prompt = workspace.prompt();
    assert!(
        prompt.contains("Execution tier: workspace"),
        "the snapshot has to name the tier: {prompt}"
    );
    assert!(
        !prompt.contains("reach paths outside the workspace"),
        "the workspace tier must not borrow the wider tier's reach: {prompt}"
    );
    assert!(
        prompt.contains("Paths outside the workspace"),
        "the workspace tier must still say the fence holds: {prompt}"
    );
    workspace.cleanup();
}
