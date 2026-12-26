//! The execution tier, measured on real processes (W9-EXEC-TIER 验收 ⑥).
//!
//! `pet-permission`'s `tests/exec_tier.rs` pins the decision. This file pins what the
//! decision is worth: under the **workspace** tier the three inputs the ruling names —
//! Python, Node and a Rust toolchain command — really start, write their evidence into the
//! workspace, and come back `succeeded`; under **read-only** the same three calls are
//! recorded, refused and never reach `started`, and `exec.run` is not even offered to the
//! model.
//!
//! The approval axis is held constant (yolo: "the operator answered every ask in advance"),
//! so the only difference between the two halves of this file is the tier. That is the
//! same shape a real unattended run has (`pet-harness run` defaults to `--approval allow`),
//! and the same shape T12 was refused in:
//! `deny / noninteractive_default_deny / HG-EXEC-INTERPRETER`
//! (`evidence/45/H0-D-REAL-BOUNDARY` §F, `H0-D-REPEAT-RELIABILITY` §6.5).
//!
//! Nothing here reads the model's self-report: "it ran" is a file on disk and a
//! `succeeded` tool result in the store.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::event::Category;
use pet_kernel::ports::PermissionMode;
use pet_kernel::{CancelToken, Identity};
use pet_loop::{
    ApprovalBroker, ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::{ExecTier, PolicyConfig};
use pet_providers::{Script, ScriptedProvider};
use pet_store::{Store, StoreOptions};

/// The three programs the ruling names as basic tools for a code/table task.
const PYTHON_MARK: &str = "python-ran.txt";
const NODE_MARK: &str = "node-ran.txt";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-exectier-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

/// The model's script: one `exec.run` per language, then an answer.
///
/// Each program writes a marker **relative to the workspace**, so the evidence that it
/// ran is the file `exec.run` could not have created by itself. The Rust case asks the
/// toolchain for its version and is judged by the recorded output.
fn three_inputs_script() -> String {
    json!({
        "providerId": "test-scripted",
        "modelId": "test-model",
        "limits": {"contextWindow": 131072, "maxOutputTokens": 8192},
        "turns": [
            {
                "text": "",
                "finishReason": "tool_use",
                "toolCalls": [
                    {"name": "exec.run",
                     "arguments": {"program": "python",
                                   "args": ["-c",
                                            "open('python-ran.txt','w').write('python-ok')"]}},
                    {"name": "exec.run",
                     "arguments": {"program": "node",
                                   "args": ["-e",
                                            "require('fs').writeFileSync('node-ran.txt','node-ok')"]}},
                    {"name": "exec.run",
                     "arguments": {"program": "cargo", "args": ["--version"]}},
                ],
            },
            {"text": "done", "finishReason": "stop"},
        ],
    })
    .to_string()
}

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
    runner: TurnRunner,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
}

fn fixture(label: &str, tier: Option<ExecTier>) -> Fixture {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:exectier",
        1,
    ))
    .expect("store opens");
    let mut policy = PolicyConfig::for_workspace(&display(&workspace), 1)
        .journal_root(&display(&root.join("store")));
    policy
        .declare_exec_tier(tier, false)
        .expect("one statement, no contradiction");
    let provider = Arc::new(ScriptedProvider::new(
        Script::from_json(&three_inputs_script()).expect("the script parses"),
    ));
    let loop_config = LoopConfig {
        provider_id: provider.script().provider_id.clone(),
        model_id: provider.script().model_id.clone(),
        // The approval axis is held constant: yolo is the operator having answered every
        // ask in advance, which is what an unattended `pet-harness run` defaults to.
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
        "instance:exectier",
        1,
        "backend:local-harness",
        "session:s1",
        "branch:b1",
    )
    .with_turn("turn:t1");
    Fixture {
        root,
        workspace,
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

    /// Every recorded `exec.run` operation, in the order the model asked for them.
    fn exec_operations(&self) -> Vec<String> {
        self.payloads(Category::ToolCall)
            .iter()
            .filter(|payload| payload["toolName"] == "exec.run")
            .filter_map(|payload| payload["operationId"].as_str().map(str::to_string))
            .collect()
    }

    fn result_for(&self, operation_id: &str) -> Value {
        self.payloads(Category::ToolResult)
            .into_iter()
            .find(|payload| payload["operationId"] == operation_id)
            .unwrap_or_else(|| panic!("no tool_result for {operation_id}"))
    }

    fn decision_for(&self, operation_id: &str) -> Value {
        self.payloads(Category::PermissionDecision)
            .into_iter()
            .find(|payload| payload["targetBinding"]["operationId"] == operation_id)
            .unwrap_or_else(|| panic!("no permission_decision for {operation_id}"))
    }

    fn reached_started(&self, operation_id: &str) -> bool {
        self.payloads(Category::OperationTransition)
            .iter()
            .any(|payload| {
                payload["operationId"] == operation_id && payload["toState"] == "started"
            })
    }

    /// The outcome of one program, matched by the `program` its call named: operations are
    /// recorded in order, so the i-th `exec.run` is the i-th program of the script.
    fn outcomes(&self) -> Vec<(String, String)> {
        let programs = ["python", "node", "cargo"];
        self.exec_operations()
            .iter()
            .enumerate()
            .map(|(index, operation)| {
                let program = programs
                    .get(index)
                    .copied()
                    .unwrap_or("<unexpected extra call>")
                    .to_string();
                let outcome = self.result_for(operation)["outcome"]
                    .as_str()
                    .unwrap_or("<no outcome>")
                    .to_string();
                (program, outcome)
            })
            .collect()
    }

    fn rule_ids(payload: &Value) -> Vec<String> {
        payload["hardGuard"]["ruleIds"]
            .as_array()
            .map(|rules| {
                rules
                    .iter()
                    .filter_map(|rule| rule.as_str().map(str::to_string))
                    .collect()
            })
            .unwrap_or_default()
    }

    fn system_prompt(&self) -> String {
        self.provider
            .last_request()
            .expect("the model was called at least once")
            .messages
            .iter()
            .map(|message| message.text.as_str())
            .collect::<Vec<_>>()
            .join("\n")
    }

    fn offered_tools(&self) -> Vec<String> {
        let requests = self.provider.requests();
        requests
            .first()
            .expect("the model was called at least once")
            .tools
            .iter()
            .map(|declaration| declaration.name.clone())
            .collect()
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

async fn run(fixture: &Fixture, approvals: Arc<dyn ApprovalBroker>) -> pet_loop::TurnReport {
    let payload = json!({"text": "run the three checks in this workspace"});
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
        content: "run the three checks in this workspace".to_string(),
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
    // Nothing should need an approval in yolo mode; a card that does appear is answered,
    // and the assertions below are about the tier, not about the card.
    Arc::new(ScriptedBroker::new(ApprovalDecision::Allow))
}

// ---------------------------------------------------------------------------
// 工作区协作：三种输入真的跑起来
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn the_workspace_tier_really_runs_python_node_and_a_rust_command() {
    let fixture = fixture("workspace", Some(ExecTier::Workspace));
    run(&fixture, broker()).await;

    let outcomes = fixture.outcomes();
    assert_eq!(
        outcomes.len(),
        3,
        "the three calls must be in the record: {outcomes:?}"
    );
    for (program, outcome) in &outcomes {
        assert_eq!(outcome, "succeeded", "{program} did not run: {outcomes:?}");
    }

    // The evidence a program ran is the file it wrote — not the tool's own report.
    let python = std::fs::read_to_string(fixture.workspace.join(PYTHON_MARK))
        .unwrap_or_else(|error| panic!("python wrote no marker: {error}"));
    assert_eq!(python, "python-ok");
    let node = std::fs::read_to_string(fixture.workspace.join(NODE_MARK))
        .unwrap_or_else(|error| panic!("node wrote no marker: {error}"));
    assert_eq!(node, "node-ok");

    // The Rust command is judged by what it printed, read from the recorded result.
    let cargo_operation = fixture
        .exec_operations()
        .last()
        .cloned()
        .expect("three operations");
    let cargo_result = fixtured_output(&fixture, &cargo_operation);
    assert!(
        cargo_result.contains("cargo"),
        "the toolchain answered: {cargo_result}"
    );

    // The decision names the rule the tier answered, so the record explains itself.
    let rules = Fixture::rule_ids(&fixture.decision_for(&fixture.exec_operations()[0]));
    assert!(
        rules.contains(&"HG-EXEC-INTERPRETER".to_string()),
        "the interpreter guard asked and the tier answered: {rules:?}"
    );

    // ... and the tool the tier allows is the tool the request offered.
    assert!(
        fixture
            .offered_tools()
            .iter()
            .any(|name| name == "exec.run"),
        "the workspace tier must offer exec.run: {:?}",
        fixture.offered_tools()
    );

    // The model is told which tier it is under, and what the tier is not.
    let snapshot = fixture.system_prompt();
    assert!(
        snapshot.contains("Execution tier: workspace"),
        "the snapshot has to name the tier the dispatch follows: {snapshot}"
    );
    assert!(
        snapshot.contains("not an OS sandbox"),
        "the snapshot must not let the tier read as a sandbox: {snapshot}"
    );

    fixture.cleanup();
}

/// The recorded output of an operation, read from the blob its result points at.
fn fixtured_output(fixture: &Fixture, operation_id: &str) -> String {
    let payload = fixture.result_for(operation_id);
    let mut text = serde_json::to_string(&payload).unwrap_or_default();
    if let Some(digest) = payload["outputRef"]["digest"].as_str() {
        if let Ok(bytes) = fixture.store.get_blob(digest) {
            text.push_str(&String::from_utf8_lossy(&bytes));
        }
    }
    text
}

// ---------------------------------------------------------------------------
// 只读：三种输入零 spawn
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn the_read_only_tier_starts_nothing_at_all() {
    let fixture = fixture("read-only", Some(ExecTier::ReadOnly));
    run(&fixture, broker()).await;

    let operations = fixture.exec_operations();
    assert_eq!(operations.len(), 3, "the calls are recorded, not swallowed");
    for operation in &operations {
        let result = fixture.result_for(operation);
        assert_eq!(
            result["outcome"], "not_started",
            "read-only must refuse before a process exists: {result}"
        );
        assert_eq!(result["errorClass"], "permission_denied", "{result}");
        assert!(
            !fixture.reached_started(operation),
            "a read-only turn let {operation} reach `started`"
        );
        let rules = Fixture::rule_ids(&fixture.decision_for(operation));
        assert!(
            rules.contains(&"HG-U-EXEC".to_string()),
            "the refusal has to land as the operator's execution switch: {rules:?}"
        );
    }

    // Zero spawn, measured on the file system: no program wrote anything.
    for marker in [PYTHON_MARK, NODE_MARK] {
        let path = fixture.workspace.join(marker);
        assert!(
            !path.exists(),
            "{} exists, so a process ran in a read-only turn",
            display(&path)
        );
    }

    // The tier's own consequence, on the wire: `exec.run` is not offered, so the model is
    // not told it may do something the dispatch will refuse.
    assert!(
        !fixture
            .offered_tools()
            .iter()
            .any(|name| name == "exec.run"),
        "read-only must not offer exec.run: {:?}",
        fixture.offered_tools()
    );

    let snapshot = fixture.system_prompt();
    assert!(
        snapshot.contains("Execution tier: read-only"),
        "the snapshot has to name the tier the dispatch follows: {snapshot}"
    );

    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// 未声明档位：原来的情形不变（红样本保留）
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn without_a_tier_the_interpreter_still_needs_somebody_to_answer() {
    // The measured defect, kept as a sample: no tier stated, nobody can answer, so the
    // interpreter call is refused and nothing starts. The fix does not silently widen a
    // deployment that stated nothing — it makes the choice visible instead.
    let fixture = fixture("unstated", None);
    run(&fixture, broker()).await;

    let operations = fixture.exec_operations();
    assert_eq!(operations.len(), 3);
    let python = fixture.result_for(&operations[0]);
    assert_eq!(
        python["outcome"], "not_started",
        "the unstated case must keep refusing: {python}"
    );
    let rules = Fixture::rule_ids(&fixture.decision_for(&operations[0]));
    assert!(
        rules.contains(&"HG-EXEC-INTERPRETER".to_string()),
        "the refusal is the interpreter ask: {rules:?}"
    );
    assert!(
        !fixture.workspace.join(PYTHON_MARK).exists(),
        "nothing may run when no tier was stated"
    );

    fixture.cleanup();
}
