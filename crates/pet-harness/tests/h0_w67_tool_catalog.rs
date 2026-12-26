//! D6 (H0-W67): a window that cannot hold the full tool declarations degrades to a
//! **catalog** instead of refusing the request.
//!
//! `docs/design/FEIYU-T0-AGENT-DESIGN.md` §10 窗口行 C.1 第 7 项后半 states the rule and
//! admits the mechanism did not exist: 「完整工具目录装不下时实测开销，并验证按需目录/压缩
//! 后普通任务仍可做」— measure the cost, and show an ordinary task still gets done under
//! the catalog. Before this lane the only answer a small window got was
//! `ContextOverflow` from `request_output_tokens`: the tools were not degraded, they were
//! a hard stop.
//!
//! What the four cases pin, each against the request the provider was actually handed:
//!
//! * `*_degrades_...` — the same tool **names** travel (no silent dropping), the
//!   parameter schemas do not, and the request says so in its own bytes
//!   (`toolCatalogDegraded: true` plus the two token measurements);
//! * `*_still_runs_...` — a degraded catalog is still a working catalog: the model calls
//!   a tool by name and the call is dispatched, prepared and executed;
//! * `*_holds_the_full_schemas_...` — a window that fits changes nothing (same names,
//!   schemas intact, no degradation fact);
//! * `*_cannot_hold_even_a_catalog_...` — the degradation is bounded: when even the
//!   catalog does not fit, the turn refuses with both numbers and sends nothing.

use std::path::PathBuf;
use std::sync::{Arc, Mutex};

use serde_json::json;

use pet_harness::{Harness, HarnessConfig};
use pet_kernel::ports::{ChatMessage, ModelLimits, PermissionMode, Role, ToolDeclaration};
use pet_kernel::{CancelToken, Identity};
use pet_loop::{
    ApprovalDecision, DisplaySink, DisplayUpdate, ScriptedBroker, SharedSteering, TurnControl,
    TurnReport,
};
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};

/// A window this fixture picks, not a floor this build claims.
///
/// The full declaration set of `pet_tools::registry` does not fit it (that is the case
/// under test); the catalog does, together with the base prompt, the capability snapshot
/// **and one tool round trip**, while still leaving the 200-token answer this window
/// reserves.
///
/// That last clause is why the number is what it is. A request is now refused before send
/// when the prompt plus its reserved answer no longer fits (`TurnSession::anchor_says_over`),
/// so the fixture has to buy the whole round trip out of the window, not only the first
/// request. Measured on the two tool-round-trip cases below: the catalog costs 1 708 tokens,
/// the base prompt 1 361, the environment tail 100, and the second request adds the tool call
/// and its answer (28 tokens for a dispatch, 175 for a refused call's replay) — 3 457 in the
/// larger case. 3 200 held that only while the guard was "prompt inside the window", with one
/// token to spare; 4 000 leaves the same scenario with real room.
const CATALOG_ONLY_WINDOW: ModelLimits = ModelLimits {
    context_window: 4_000,
    max_output_tokens: 200,
};

/// A window no reasonable declaration set can fill: full schemas, catalog and the base
/// prompt all exceed it, so the bounded degradation has to give up and say why.
const IMPOSSIBLE_WINDOW: ModelLimits = ModelLimits {
    context_window: 600,
    max_output_tokens: 100,
};

/// The scripted provider's own declaration: everything fits, nothing changes.
const ROOMY_WINDOW: ModelLimits = ModelLimits {
    context_window: 131_072,
    max_output_tokens: 8_192,
};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-h0-w67-catalog-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

/// Records the diagnostics the loop reports, so "the operator was told" is a fact a test
/// can read instead of a claim about a `NullDisplay`.
#[derive(Default)]
struct RecordingDisplay {
    diagnostics: Mutex<Vec<String>>,
}

impl RecordingDisplay {
    fn notes(&self) -> Vec<String> {
        self.diagnostics.lock().expect("diagnostics lock").clone()
    }
}

impl DisplaySink for RecordingDisplay {
    fn display(&self, _update: DisplayUpdate<'_>) {}
    fn diagnostic(&self, _identity: &Identity, kind: &str, note: &str) {
        self.diagnostics
            .lock()
            .expect("diagnostics lock")
            .push(format!("{kind}: {note}"));
    }
    fn durable(&self, _event: &pet_kernel::EventEnvelope) {}
}

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    provider: Arc<ScriptedProvider>,
    harness: Arc<Harness>,
    display: Arc<RecordingDisplay>,
    identity: Identity,
}

impl Fixture {
    fn new(label: &str, script: Script) -> Fixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        let provider = Arc::new(ScriptedProvider::new(script));
        let mut config = HarnessConfig::new(&root, &workspace);
        config.profile_id = "profile:h0-w67-catalog".to_string();
        // `fs.read` is pre-approved in this mode, so a round that reads a file is the
        // ordinary path and not an approval question.
        config.loop_config.mode = PermissionMode::Interactive;
        config.loop_config.interactive = true;
        config.loop_config.ui_available = true;
        let harness = Harness::open(config)
            .expect("the harness opens")
            .with_provider(provider.clone());
        let identity = harness.instance_identity().with_turn("turn:t1");
        Fixture {
            root,
            workspace,
            provider,
            harness: Arc::new(harness),
            display: Arc::new(RecordingDisplay::default()),
            identity,
        }
    }

    fn control(&self) -> TurnControl {
        TurnControl {
            cancel: CancelToken::new(),
            display: self.display.clone(),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        }
    }

    async fn run(&self, payload: serde_json::Value) -> Result<TurnReport, String> {
        self.harness
            .run_once(
                self.identity.clone(),
                "submission:sub1",
                &payload,
                self.control(),
            )
            .await
    }

    fn last_request(&self) -> pet_kernel::ports::ProviderRequest {
        self.provider
            .last_request()
            .expect("the provider was called")
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }

    fn write(&self, name: &str, text: &str) -> PathBuf {
        let path = self.workspace.join(name);
        std::fs::write(&path, text).expect("write fixture file");
        path
    }
}

fn system_text(messages: &[ChatMessage]) -> String {
    messages
        .iter()
        .filter(|message| message.role == Role::System)
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n")
}

fn tool_text(messages: &[ChatMessage]) -> String {
    messages
        .iter()
        .filter(|message| message.role == Role::Tool)
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n")
}

fn names(tools: &[ToolDeclaration]) -> Vec<String> {
    let mut names: Vec<String> = tools.iter().map(|tool| tool.name.clone()).collect();
    names.sort();
    names
}

/// The declared parameter properties of a tool, as the wire carries them.
fn declared_fields(tool: &ToolDeclaration) -> Vec<String> {
    tool.parameters
        .get("properties")
        .and_then(|value| value.as_object())
        .map(|object| object.keys().cloned().collect())
        .unwrap_or_default()
}

/// A window that cannot hold the full declarations still reaches the model: the tools
/// travel as a catalog (name plus one line, no parameter schema), nothing is dropped, and
/// the request says what it did.
#[tokio::test(flavor = "multi_thread")]
async fn a_window_that_cannot_hold_the_schemas_degrades_to_a_catalog() {
    // The reference set: what the same turn attaches when the window has room.
    let roomy = Fixture::new(
        "roomy-reference",
        Script::new(vec![ScriptedTurn::text("ok")]).with_limits(ROOMY_WINDOW),
    );
    roomy
        .run(json!({"text": "say ok"}))
        .await
        .expect("the roomy turn runs");
    let full = roomy.last_request();
    let full_names = names(&full.tools);
    assert!(
        !full_names.is_empty(),
        "the fixture needs a tool set to talk about"
    );
    let full_schema_fields = full
        .tools
        .iter()
        .map(declared_fields)
        .max_by_key(|fields| fields.len())
        .unwrap_or_default();
    assert!(
        !full_schema_fields.is_empty(),
        "the reference request has to carry a parameter schema to drop"
    );
    roomy.cleanup();

    let narrow = Fixture::new(
        "catalog-only",
        Script::new(vec![ScriptedTurn::text("done, the task is small")])
            .with_limits(CATALOG_ONLY_WINDOW),
    );
    let report = narrow
        .run(json!({"text": "say done"}))
        .await
        .expect("a window that only holds a catalog still serves the turn");
    let request = narrow.last_request();
    let system = system_text(&request.messages);

    assert_eq!(
        names(&request.tools),
        full_names,
        "a degraded catalog keeps every tool name: dropping tools silently would leave the \
         model unable to even ask for what the harness has"
    );
    for tool in &request.tools {
        assert!(
            declared_fields(tool).is_empty(),
            "the degraded declaration of {} still carries its parameter schema, which is \
             exactly the bytes this degradation exists to save: {:?}",
            tool.name,
            tool.parameters
        );
        assert_eq!(
            tool.parameters.get("type").and_then(|value| value.as_str()),
            Some("object"),
            "the degraded declaration is still a valid empty-arguments tool, not a free-form \
             blob: {:?}",
            tool.parameters
        );
        assert!(
            !tool.description.trim().is_empty(),
            "the catalog keeps one line of description for {} so its purpose stays \
             discoverable",
            tool.name
        );
        assert!(
            tool.description.lines().count() <= 1,
            "the catalog line for {} is more than one line: {:?}",
            tool.name,
            tool.description
        );
    }
    assert!(
        system.contains("toolCatalogDegraded: true"),
        "the request has to say, in its own bytes, that the declarations were degraded: \
         {system}"
    );
    assert!(
        system.contains("saved") && system.contains("token"),
        "the request names what the degradation saved, so the cost is measurable from the \
         request alone: {system}"
    );
    assert_eq!(
        report.terminal_state,
        pet_kernel::event::TerminalState::DeliveredUnverified,
        "an ordinary task still gets done on a catalog: the answer is delivered and the only \
         thing this turn does not claim is an independent verdict (this fixture declares no \
         verification spec): {:?} {:?}",
        report.terminal_state,
        report.reason_codes
    );
    assert!(
        report.answer.contains("done"),
        "the model's answer still arrives: {:?}",
        report.answer
    );
    let notes = narrow.display.notes();
    assert!(
        notes.iter().any(|note| note.contains("catalog")),
        "the operator is told which tool declarations were degraded: {notes:?}"
    );
    narrow.cleanup();
}

/// A degraded catalog is still a working catalog: the model calls a tool by name, the
/// call is prepared against the real schema and executed, and its result reaches the next
/// request.
#[tokio::test(flavor = "multi_thread")]
async fn a_degraded_catalog_still_runs_the_tool_the_model_calls() {
    let fixture = Fixture::new(
        "catalog-call",
        // The model cannot see the parameter schema, so this script states the call the
        // way a model that read a refusal would: the path the task named. What is under
        // test is that the *dispatch* path is still live, not that a blind call is likely.
        Script::new(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.read".to_string(),
                arguments: json!({"path": "note.txt"}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("the file says hello"),
        ])
        .with_limits(CATALOG_ONLY_WINDOW),
    );
    fixture.write("note.txt", "hello from the catalog test\n");
    let report = fixture
        .run(json!({"text": "read note.txt and tell me what it says"}))
        .await
        .expect("the turn runs");
    assert!(
        report.tool_executions >= 1,
        "a tool named in a degraded catalog is still dispatched: {:?} {:?}",
        report.tool_executions,
        report.reason_codes
    );
    let request = fixture.last_request();
    let results = tool_text(&request.messages);
    assert!(
        results.contains("hello from the catalog test"),
        "the tool's own output reaches the model, so the call really ran: {results}"
    );
    let system = system_text(&request.messages);
    assert!(
        system.contains("toolCatalogDegraded: true"),
        "the degradation stays stated for the whole turn instead of flapping back and forth \
         under a cache prefix: {system}"
    );
    fixture.cleanup();
}

/// A window that has room changes nothing: the declaration the model sees is byte-equal
/// to what the tool registry declares, and no degradation is claimed.
#[tokio::test(flavor = "multi_thread")]
async fn a_window_that_holds_the_full_schemas_is_untouched() {
    let fixture = Fixture::new(
        "roomy",
        Script::new(vec![ScriptedTurn::text("ok")]).with_limits(ROOMY_WINDOW),
    );
    fixture
        .run(json!({"text": "say ok"}))
        .await
        .expect("the turn runs");
    let request = fixture.last_request();
    let system = system_text(&request.messages);
    assert!(
        !system.contains("toolCatalogDegraded"),
        "a request that fits must not claim a degradation: {system}"
    );
    let registry = pet_tools::registry(&fixture.workspace);
    for name in ["fs.read", "fs.write", "exec.run"] {
        let declared = registry
            .declarations()
            .into_iter()
            .find(|declaration| declaration.name == name)
            .unwrap_or_else(|| panic!("the production registry declares {name}"));
        let sent = request
            .tools
            .iter()
            .find(|tool| tool.name == name)
            .unwrap_or_else(|| panic!("{name} is offered by this fixture"));
        assert_eq!(
            sent, &declared,
            "{name} travels exactly as the registry declares it when the window holds it"
        );
    }
    assert!(
        !fixture
            .display
            .notes()
            .iter()
            .any(|note| note.contains("catalog")),
        "nothing is reported as degraded on a request that fits: {:?}",
        fixture.display.notes()
    );
    fixture.cleanup();
}

/// The degradation is bounded: when even a catalog does not fit, the turn refuses with
/// both numbers and sends nothing.
#[tokio::test(flavor = "multi_thread")]
async fn a_window_that_cannot_hold_even_a_catalog_refuses_with_the_numbers() {
    let fixture = Fixture::new(
        "impossible",
        Script::new(vec![ScriptedTurn::text("never sent")]).with_limits(IMPOSSIBLE_WINDOW),
    );
    let error = fixture
        .run(json!({"text": "say something"}))
        .await
        .expect_err("a window smaller than the prompt has to refuse the turn, not send it");
    assert!(
        error.contains("catalog"),
        "the refusal says the catalog was already tried, so the caller knows the last \
         remedy is spent: {error}"
    );
    assert_eq!(
        fixture.provider.call_count(),
        0,
        "nothing was sent: a request the endpoint can only reject is not sent"
    );
    fixture.cleanup();
}

/// The catalog keeps a tool **callable**, and the parameter names are recoverable from the
/// refusal: a call whose arguments do not match the real schema is refused before anything
/// runs, and the refusal names the field.
///
/// This is what the degraded catalog's own sentence tells the model to do ("recover the
/// parameters from that answer instead of guessing twice"), and it is the reason the
/// degradation costs discoverability of *shapes* but not of *capabilities*.
#[tokio::test(flavor = "multi_thread")]
async fn a_degraded_catalog_refusal_names_the_field_so_the_call_can_be_retried() {
    let fixture = Fixture::new(
        "catalog-retry",
        Script::new(vec![
            // The model cannot see `required: ["path"]`, so it calls with nothing.
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.read".to_string(),
                arguments: json!({}),
                delay_ms: None,
            }]),
            ScriptedTurn::text("the refusal named the field"),
        ])
        .with_limits(CATALOG_ONLY_WINDOW),
    );
    fixture.write("note.txt", "the retry reads this\n");
    let report = fixture
        .run(json!({"text": "read note.txt"}))
        .await
        .expect("the turn runs");
    let request = fixture.last_request();
    let system = system_text(&request.messages);
    assert!(
        system.contains("toolCatalogDegraded: true"),
        "this case is only about the degraded catalog: {system}"
    );
    let refusal = tool_text(&request.messages);
    assert!(
        refusal.contains("path"),
        "the refusal has to name the argument the tool needs, or a model that cannot see the \
         schema has no way back: {refusal}"
    );
    assert!(
        report.tool_executions == 0,
        "a call whose arguments do not match the schema runs nothing: {:?}",
        report.tool_executions
    );
    fixture.cleanup();
}
