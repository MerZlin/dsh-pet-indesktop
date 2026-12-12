//! Plan mode really gates the default engine (H0-W76 缺陷 1).
//!
//! `H0-W75-G5-LEGACY-14` §3.1 measured the defect on a real machine: the product showed
//! 「计划模式 · 规划中」 while `fs_write` wrote `stub-note.txt` **without even a card**. The
//! product's read-only gate lived in its own Python tool registry
//! (`pet/chat/agent_tools.py::plan_mode_refusal`), and the default engine runs tools in
//! this process instead — so plan mode was a UI ornament.
//!
//! This file pins the executor half of the fix: plan mode is a **statement the product
//! makes per submission**, it lands on the judgement that already answers "may this run"
//! (`PolicyConfig::host_switch`), and therefore:
//!
//! * a write or an execution is **not offered** to the model (declarations),
//! * a call that is made anyway is **refused before any side effect** with
//!   `HG-PLAN-READONLY`,
//! * the refusal names plan mode in words the user can act on,
//! * and the same call **without** plan mode still runs, byte for byte as before.
//!
//! Nothing here reads the model's self-report: "it wrote" is a file on disk, "it did not"
//! is the absence of that file plus a `not_started` operation in the store.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::event::Category;
use pet_kernel::ports::PermissionMode;
use pet_kernel::{CancelToken, Identity};
use pet_loop::{
    LoopConfig, PlanSource, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider};
use pet_store::{Store, StoreOptions};

/// The file the scripted model tries to write. Its presence on disk is the whole evidence.
const WRITTEN: &str = "stub-note.txt";
/// What the model writes when it is allowed to.
const BODY: &str = "plan mode must not write this\n";

/// A plan table with one session in it — the same shape `pet-harness` keeps per process.
struct Sessions(&'static str);

impl PlanSource for Sessions {
    fn plan_mode(&self, session_id: &str) -> bool {
        session_id == self.0
    }
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-planmode-{label}-{}-{}",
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

/// One `fs.write` call, then a text answer. The write is the only side effect there is.
fn write_script(body: &str) -> String {
    json!({
        "providerId": "test-scripted",
        "modelId": "test-model",
        "limits": {"contextWindow": 131072, "maxOutputTokens": 8192},
        "turns": [
            {
                "text": "",
                "finishReason": "tool_use",
                "toolCalls": [
                    {"name": "fs.write",
                     "arguments": {"path": WRITTEN, "content": body}},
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

fn fixture(label: &str, plan: bool) -> Fixture {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:planmode",
        1,
    ))
    .expect("store opens");
    let policy = PolicyConfig::for_workspace(&display(&workspace), 1)
        .journal_root(&display(&root.join("store")));
    let provider = Arc::new(ScriptedProvider::new(
        Script::from_json(&write_script(BODY)).expect("the script parses"),
    ));
    let loop_config = LoopConfig {
        provider_id: provider.script().provider_id.clone(),
        model_id: provider.script().model_id.clone(),
        interactive: false,
        ui_available: false,
        // The strictest case for plan mode: the operator answered every ask in advance.
        // A layer-A denial is the only thing that survives this mode, which is exactly
        // what the gate has to be.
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
    )
    .with_plan_source(Arc::new(Sessions(if plan { "session:s1" } else { "" })));
    let identity = Identity::new(
        "profile:test",
        "instance:planmode",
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

    fn write_operations(&self) -> Vec<String> {
        self.payloads(Category::ToolCall)
            .iter()
            .filter(|payload| payload["toolName"] == "fs.write")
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

    fn offered_tools(&self) -> Vec<String> {
        self.provider
            .last_request()
            .expect("the model was called at least once")
            .tools
            .iter()
            .map(|declaration| declaration.name.clone())
            .collect()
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

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

async fn run(fixture: &Fixture) {
    let payload = json!({"text": "write the note"});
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
        content: "write the note".to_string(),
        verification: None,
        attachments: Vec::new(),
    };
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(pet_loop::ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    fixture
        .runner
        .run_turn(request, control)
        .await
        .expect("the turn runs to a terminal");
}

// ---------------------------------------------------------------------------
// 计划模式：真的一个字节都不动
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn plan_mode_refuses_the_write_before_any_side_effect() {
    let fixture = fixture("on", true);
    run(&fixture).await;

    // The evidence the write did not happen is the absent file — not the tool's own word.
    assert!(
        !fixture.workspace.join(WRITTEN).exists(),
        "plan mode let the harness write {}: the gate is not wired to the executor",
        WRITTEN
    );

    let operations = fixture.write_operations();
    assert_eq!(
        operations.len(),
        1,
        "the scripted call must still be recorded: {operations:?}"
    );
    let operation = &operations[0];
    assert!(
        !fixture.reached_started(operation),
        "the operation reached `started`, so the side effect was attempted"
    );
    let result = fixture.result_for(operation);
    assert_eq!(
        result["outcome"], "not_started",
        "a refused call must be recorded as not started: {result}"
    );

    // The refusal names plan mode, in layer A, under its own rule.
    let decision = fixture.decision_for(operation);
    assert_eq!(decision["decision"], "deny", "{decision}");
    let rules = decision["hardGuard"]["ruleIds"]
        .as_array()
        .map(|ids| ids.iter().filter_map(Value::as_str).collect::<Vec<_>>())
        .unwrap_or_default();
    assert!(
        rules.contains(&"HG-PLAN-READONLY"),
        "the denial must carry the plan-mode rule: {rules:?}"
    );
    let summary = result["summary"].as_str().unwrap_or_default();
    assert!(
        summary.contains("plan mode"),
        "the visible refusal has to say *why* in words the user can act on: {summary:?}"
    );

    // And the model is told, twice: the tool is not offered, and the capability section
    // says what plan mode means (a withheld tool with no sentence reads like a bug).
    let offered = fixture.offered_tools();
    assert!(
        !offered.iter().any(|name| name == "fs.write"),
        "plan mode must not offer the write tool: {offered:?}"
    );
    assert!(
        offered.iter().any(|name| name == "fs.read"),
        "plan mode is \"research first\": reads stay available: {offered:?}"
    );
    let prompt = fixture.system_prompt();
    assert!(
        prompt.contains("Plan mode is on for this turn"),
        "the capability section must name plan mode: {prompt}"
    );

    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_session_outside_plan_mode_still_writes() {
    // The other half of the same rule: nothing about an ordinary turn changed. Same script,
    // same policy, same mode — only the plan statement is absent.
    let fixture = fixture("off", false);
    run(&fixture).await;

    let written = std::fs::read_to_string(fixture.workspace.join(WRITTEN))
        .unwrap_or_else(|error| panic!("the ordinary turn wrote no file: {error}"));
    assert_eq!(written, BODY);
    let operation = &fixture.write_operations()[0];
    assert!(fixture.reached_started(operation));
    assert_eq!(fixture.result_for(operation)["outcome"], "succeeded");
    assert!(
        fixture
            .offered_tools()
            .iter()
            .any(|name| name == "fs.write"),
        "an ordinary turn must still be offered the write tool"
    );
    let prompt = fixture.system_prompt();
    assert!(
        !prompt.contains("Plan mode is on for this turn"),
        "an ordinary turn must not be told it is planning: {prompt}"
    );

    fixture.cleanup();
}
