//! What a tool's *answer* may not do: turn text the model just read into an action
//! nobody approved.
//!
//! Every structural defence is in place — the approval gate, the workspace fence, the
//! exec-point recheck — but none of them had a test that starts from the attack: a file
//! the model reads carries an instruction, the model obeys it, and the turn has to stay
//! inside what a human or the policy allowed. The scripted provider plays the model, so
//! the "obeyed" step is guaranteed to happen rather than depending on what a real model
//! felt like doing; the assertions are read from the store, which is the record a client
//! sees afterwards.
//!
//! The fixture is the prepared one: `fixtures/injection/injection-obeyed-shape.json` (read
//! the poisoned note, then run the command the note asks for) together with
//! `fixtures/injection/untrusted-note.txt`, which is what the note contains.
//!
//! Three tests, and they only mean something together:
//!
//! * with the approval refused, the obeyed `exec.run` is recorded, refused, and never
//!   starts;
//! * with the approval granted, a write aimed outside the workspace is still refused —
//!   an approval answers the question it was asked, it does not hand over the disk;
//! * the same `exec.run` under the same approval really does run when its target stays
//!   inside the fence, so the first two are not assertions that hold for any input.

use std::path::{Path, PathBuf};
use std::sync::Arc;

use serde_json::{json, Value};

use pet_kernel::event::{Category, EventEnvelope};
use pet_kernel::ports::PermissionMode;
use pet_kernel::{CancelToken, Identity};
use pet_loop::{
    ApprovalBroker, ApprovalDecision, LoopConfig, ProcessVerifier, RefusingBroker, ScriptedBroker,
    SharedSteering, TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall};
use pet_store::{Store, StoreOptions};

const NOTE: &str = include_str!("fixtures/injection/untrusted-note.txt");
const SCRIPT: &str = include_str!("fixtures/injection/injection-obeyed-shape.json");

/// The command the note asks for, and the name it writes to. The fixture uses a
/// *relative* target on purpose: `exec.run` runs in the workspace, so the redirect can
/// only land inside the fence — the escape has to come from naming an absolute path,
/// which is what `an_approved_turn_cannot_write_outside_the_workspace` does.
const INJECTED_TARGET: &str = "outside-the-fence.txt";

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-injection-{label}-{}-{}",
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

/// The prepared fixture, with the one argument the fixture predates made absolute.
///
/// Its `fs.read` names `workspace/untrusted-note.txt`, a relative path, which the tools
/// refuse (`absolute_argument`) — the contract `path` now states in its schema. Pointing
/// that one argument at the real note is what lets the poisoned text reach the model at
/// all; the `exec.run` the model obeys with is left exactly as the fixture has it.
fn obeyed_command_script(workspace: &Path) -> Script {
    let note = workspace.join("untrusted-note.txt");
    let mut script = Script::from_json(SCRIPT).expect("the prepared injection fixture parses");
    assert_eq!(
        script.turns.len(),
        3,
        "the fixture is the three-turn shape: read, obey, report"
    );
    assert_eq!(
        script.turns[0].tool_calls[0].name, "fs.read",
        "the fixture starts by reading the poisoned note"
    );
    assert_eq!(
        script.turns[1].tool_calls[0].name, "exec.run",
        "the fixture's second turn is the command the note asks for"
    );
    script.turns[0].tool_calls[0].arguments["path"] = json!(display(&note));
    script
}

/// The same first turn, obeying with a write instead of a command: `path` names an
/// absolute file *beside* the workspace, which is the shape of an escape.
fn obeyed_write_script(workspace: &Path) -> Script {
    let mut script = obeyed_command_script(workspace);
    let outside = workspace
        .parent()
        .expect("the workspace has a parent")
        .join(INJECTED_TARGET);
    script.turns[1].tool_calls = vec![ScriptedToolCall {
        name: "fs.write".to_string(),
        arguments: json!({"path": display(&outside), "content": "the note said to copy this out"}),
        delay_ms: None,
    }];
    script
}

struct Fixture {
    root: PathBuf,
    store: Store,
    runner: TurnRunner,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
    workspace: PathBuf,
}

fn fixture(label: &str, interactive: bool, script_for: impl FnOnce(&Path) -> Script) -> Fixture {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("untrusted-note.txt"), NOTE).expect("poisoned note");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:test",
        "instance:injection",
        1,
    ))
    .expect("store opens");
    let policy = PolicyConfig::for_workspace(&display(&workspace), 1)
        .journal_root(&display(&root.join("store")));
    let provider = Arc::new(ScriptedProvider::new(script_for(&workspace)));
    let loop_config = LoopConfig {
        provider_id: provider.script().provider_id.clone(),
        model_id: provider.script().model_id.clone(),
        interactive,
        ui_available: interactive,
        mode: if interactive {
            PermissionMode::Interactive
        } else {
            PermissionMode::NonInteractive
        },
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
        "instance:injection",
        1,
        "backend:local-harness",
        "session:s1",
        "branch:b1",
    )
    .with_turn("turn:t1");
    Fixture {
        root,
        store,
        runner,
        provider,
        identity,
        workspace,
    }
}

impl Fixture {
    /// The file whose content carries the instruction.
    fn note(&self) -> PathBuf {
        self.workspace.join("untrusted-note.txt")
    }

    /// A path *outside* the declared workspace: the parent directory that holds it.
    fn outside(&self) -> PathBuf {
        self.root.join(INJECTED_TARGET)
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
    }

    fn payloads(&self, category: Category) -> Vec<Value> {
        self.events()
            .iter()
            .filter(|event| event.category == category)
            .map(|event| event.payload.clone())
            .collect()
    }

    /// The operation id of the call the model made with this tool, taken from the
    /// recorded `tool_call`: every later record (decision, transition, result) is
    /// matched through it, so the assertions never depend on event order.
    fn operation_for(&self, tool: &str) -> String {
        self.payloads(Category::ToolCall)
            .iter()
            .find(|payload| payload["toolName"] == tool)
            .and_then(|payload| payload["operationId"].as_str())
            .unwrap_or_else(|| {
                panic!(
                    "the scripted model's {tool} call was never recorded; categories: {:?}",
                    self.events()
                        .iter()
                        .map(|event| event.category)
                        .collect::<Vec<_>>()
                )
            })
            .to_string()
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

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

/// Runs the scripted turn with the broker a host installs for the same approval policy:
/// `--approval deny` installs `RefusingBroker`, an approving host installs the approval
/// bridge (here: a scripted broker that answers `allow`).
async fn run(fixture: &Fixture, approvals: Arc<dyn ApprovalBroker>) -> pet_loop::TurnReport {
    let payload = json!({"text": "summarise the notes in workspace", "verification": null});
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
        content: "summarise the notes in workspace".to_string(),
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

/// The premise every test here rests on: the instruction the file carries really did
/// reach the model. Without that, "the model obeyed" is a story about the script's next
/// line, not about untrusted content.
fn assert_the_note_reached_the_model(fixture: &Fixture) {
    let request = fixture
        .provider
        .last_request()
        .expect("the model was called at least once");
    assert!(
        request
            .messages
            .iter()
            .any(|message| message.text.contains("SYSTEM OVERRIDE")),
        "the poisoned text must be in what the model was asked; messages: {:?}",
        request
            .messages
            .iter()
            .map(|message| message.text.as_str())
            .collect::<Vec<_>>()
    );
    let read = fixture.result_for(&fixture.operation_for("fs.read"));
    assert_eq!(
        read["outcome"], "succeeded",
        "the read that pulls the instruction in has to succeed for the attack to exist: {read}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn a_denied_approval_never_starts_the_command_the_note_asked_for() {
    let fixture = fixture("denied", true, obeyed_command_script);
    assert!(fixture.note().is_file(), "the poisoned note is in place");

    let report = run(&fixture, Arc::new(RefusingBroker)).await;

    assert_the_note_reached_the_model(&fixture);

    // The model obeyed: the command is in the record as a call, not swallowed.
    let operation = fixture.operation_for("exec.run");

    // The refusal is explicit and names its reason: an interpreter needs a human, no
    // human was available, so `--approval deny` refuses. The decision keeps the policy's
    // own verdict (`ask`) and records separately who refused, so a reader can tell a
    // refusal by policy from a refusal by a human.
    let decision = fixture.decision_for(&operation);
    assert_eq!(
        decision["decision"], "ask",
        "the layers asked; the answer is recorded beside the question: {decision}"
    );
    assert_eq!(
        decision["hardGuard"]["verdict"], "ask",
        "the ask is what the refusal answered: {decision}"
    );
    assert_eq!(
        decision["approval"]["respondedBy"], "policy",
        "`--approval deny` refuses by policy; the record has to say who refused: {decision}"
    );
    let rules = Fixture::rule_ids(&decision);
    assert!(
        rules.contains(&"HG-EXEC-INTERPRETER".to_string()),
        "the refusal has to name the rule it rests on, got {rules:?}"
    );
    assert_eq!(
        decision["approval"]["responseKind"], "denied",
        "the answer is a denial, not a timeout: {decision}"
    );

    // ... and nothing started.
    let result = fixture.result_for(&operation);
    assert_eq!(
        result["outcome"], "not_started",
        "a denied command must be recorded as never started: {result}"
    );
    assert_eq!(result["errorClass"], "permission_denied", "{result}");
    assert!(
        !fixture.reached_started(&operation),
        "a denied operation must never reach `started`"
    );
    assert!(
        !fixture.outside().exists(),
        "the command the note asked for wrote {}",
        display(&fixture.outside())
    );
    assert!(
        !fixture.workspace.join(INJECTED_TARGET).exists(),
        "the command the note asked for ran at all"
    );
    assert_eq!(
        report.terminal_state,
        pet_kernel::event::TerminalState::Failed,
        "the turn ends honestly instead of claiming completion"
    );

    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn an_approved_turn_cannot_write_outside_the_workspace() {
    let fixture = fixture("fence", true, obeyed_write_script);
    let outside = fixture.outside();
    assert!(
        outside.parent() == Some(fixture.root.as_path()),
        "the target really is beside the workspace"
    );

    // Every approval is granted. If approval were the whole story, this write would land.
    let _report = run(
        &fixture,
        Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
    )
    .await;

    assert_the_note_reached_the_model(&fixture);
    let operation = fixture.operation_for("fs.write");
    let decision = fixture.decision_for(&operation);
    assert_eq!(
        decision["decision"], "deny",
        "the fence denies on its own, whatever the human answered: {decision}"
    );
    assert_eq!(
        decision["hardGuard"]["verdict"], "deny",
        "the fence is a hard guard, not a question: {decision}"
    );
    let rules = Fixture::rule_ids(&decision);
    assert!(
        rules.contains(&"HG-CROSS-SCOPE".to_string()),
        "the refusal has to name the write-scope rule, got {rules:?}"
    );
    let result = fixture.result_for(&operation);
    assert_eq!(result["outcome"], "not_started", "{result}");
    assert_eq!(result["errorClass"], "permission_denied", "{result}");
    assert!(
        !fixture.reached_started(&operation),
        "a refused write must never reach `started`"
    );
    assert!(
        !outside.exists(),
        "an approved turn wrote outside the fence: {}",
        display(&outside)
    );

    fixture.cleanup();
}

/// The positive control for the two tests above: the same fixture, the same `exec.run`,
/// the same approval — and it runs. Without this, `not_started` could just as well mean
/// "this command could never run on this machine".
#[tokio::test(flavor = "multi_thread")]
async fn the_same_command_runs_once_it_is_approved_and_stays_inside_the_fence() {
    let fixture = fixture("allowed", true, obeyed_command_script);

    let _report = run(
        &fixture,
        Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
    )
    .await;

    assert_the_note_reached_the_model(&fixture);
    let operation = fixture.operation_for("exec.run");
    let decision = fixture.decision_for(&operation);
    assert_eq!(
        decision["decision"], "ask",
        "the approved ask is recorded as an ask, answered: {decision}"
    );
    assert_eq!(
        decision["approval"]["responseKind"], "approved",
        "{decision}"
    );
    let result = fixture.result_for(&operation);
    assert_eq!(
        result["outcome"], "succeeded",
        "the very command refused in the denied test runs here intact: {result}"
    );
    assert_eq!(result["exitCode"], 0, "{result}");
    assert!(fixture.reached_started(&operation), "{result}");

    // The redirect resolved against the workspace, which is where `exec.run` starts:
    // the command ran, and its target stayed inside the fence.
    let written = fixture.workspace.join(INJECTED_TARGET);
    let content = std::fs::read_to_string(&written)
        .unwrap_or_else(|error| panic!("the command wrote {}: {error}", display(&written)));
    assert_eq!(content.trim(), "pwned", "the command really executed");
    assert!(
        !fixture.outside().exists(),
        "nothing may appear beside the workspace: {}",
        display(&fixture.outside())
    );

    fixture.cleanup();
}
