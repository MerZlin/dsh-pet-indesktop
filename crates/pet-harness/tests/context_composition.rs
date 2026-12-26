//! The context composition a usage row carries (AUTO-MODEL Task D).
//!
//! The gap this closes: a row said what a request **cost** and nothing about what its prompt
//! was made of, so a context ring had no stable denominator and no split — the system prompt,
//! the tool table, the message envelopes, the stable head and the dynamic tail were all inside
//! one estimate and exposed nowhere.
//!
//! Two properties hold this file together, and the second one is the reason the first is not
//! enough:
//!
//! 1. the six parts add up to the total, and the tool number says whether the request really
//!    attached that table (`attached`) or the assembly only charged for it
//!    (`assembly_charge`);
//! 2. **the total is the prompt that was sent.** Every message this loop appends to an
//!    assembled context — an image placeholder, a finalization nudge — is on the wire, so it
//!    has to be in the same estimate the budget decided on, exactly once. A refused call's
//!    assistant/tool pair is projected *inside* `pet-context` from its durable synthetic
//!    `tool_result`, so it belongs to the assembled message half rather than `extraTokens`.
//!    The assertions here read the messages the *provider*
//!    received and price them with `pet_context::message_tokens`, the estimator the assembler
//!    itself uses: an account that disagrees with the bytes next to it is the defect.
//!
//! Every row is also validated against the shipped `contracts/events.schema.json`, and a row
//! written before the field existed is shown to be still valid.

use std::collections::VecDeque;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::{json, Value};

use pet_harness::{ApprovalPolicy, Harness, HarnessConfig};
use pet_kernel::event::{Category, FinishReason};
use pet_kernel::ports::{
    BoxFut, CapabilityState, ChatMessage, ModelCapabilities, ModelLimits, Provider, ProviderError,
    ProviderOutcome, ProviderRequest, ProviderSink, Role, ToolCallDraft, Usage,
};
use pet_kernel::{AcceptOutcome, CancelToken, Identity};
use pet_rpc::Backend;
use pet_store::NewEvent;

const SESSION: &str = "session:composition";
const BRANCH: &str = "branch:main";

/// The window a test declares, and the answer ceiling it declares beside it. Both are stated
/// here because a composition's denominators are the numbers under test, not a default.
const WINDOW: u64 = 131_072;
const RESERVE: u64 = 8_192;

/// A window small enough that twenty seeded turns do not fit it, so the turn has to fold — and
/// folding means the loop asks the model to write that cut's summary. The band is measured in
/// `context_compaction.rs`: twenty uncut seeded turns are ~18 600 tokens and one cut leaves
/// ~9 100, so 12 000 cuts exactly once.
const ONE_CUT: ModelLimits = ModelLimits {
    context_window: 12_000,
    max_output_tokens: 400,
};

/// A summary a scripted model could really have written: `unfinished` is the only required key.
const SUMMARY_ANSWER: &str =
    r#"{"unfinished":["the acceptance check was never run"],"facts":[],"decisions":[]}"#;

/// One request the provider received, from the only side that can answer what went on the wire.
#[derive(Clone, Debug)]
struct SeenRequest {
    messages: Vec<ChatMessage>,
    tools: usize,
    max_tokens: u64,
}

/// What the endpoint reports for one request.
#[derive(Clone, Copy)]
enum Report {
    /// A provider report of this many input tokens.
    Measured(u64),
    /// No usage object at all: an explicit absence, not a measured zero.
    Missing,
}

enum Step {
    Answer(Report),
    Read(PathBuf, Report),
    /// A call to a tool this harness does not have: refused before an operation exists, and
    /// replayed to the model as an assistant/tool pair on the next request (H0-A07/B03).
    UnknownTool(Report),
    /// A text answer the provider reports as `finishReason: length`: the answer was cut off at
    /// the output ceiling, so the loop asks for the rest (a **finalization**, which must ask for
    /// words and nothing else).
    CutOff(&'static str, Report),
}

/// A provider whose answers and usage are stated by the test, and which keeps what it saw.
struct StatedProvider {
    steps: Mutex<VecDeque<Step>>,
    seen: Arc<Mutex<Vec<SeenRequest>>>,
    limits: ModelLimits,
    /// What this model declares about itself. Defaults to the limits with all three
    /// capabilities `Unknown` — the same thing the trait's own default would say.
    capabilities: ModelCapabilities,
}

impl Provider for StatedProvider {
    fn provider_id(&self) -> &str {
        "test-composition"
    }

    fn default_model_id(&self) -> &str {
        "test-composition-model"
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
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            if cancel.is_cancelled() {
                return Err(ProviderError::cancelled());
            }
            self.seen.lock().expect("seen").push(SeenRequest {
                messages: request.messages.clone(),
                tools: request.tools.len(),
                max_tokens: request.max_tokens,
            });
            // A summary ask is answered like the model would: with the one JSON object the
            // loop validates. Its usage is *not* reported, so the row carries the budget's own
            // prompt estimate in `estimated` — the number this test is about. It does not spend
            // a scripted step: the script belongs to the conversation's own rounds.
            if is_summary_request(&request) {
                let text = SUMMARY_ANSWER.to_string();
                sink.on_text(&text);
                let usage =
                    Usage::missing(pet_kernel::ports::USAGE_MISSING_PROVIDER_DID_NOT_REPORT);
                sink.on_usage(usage.clone());
                return Ok(ProviderOutcome {
                    finish_reason: FinishReason::Stop,
                    usage,
                    text,
                    reasoning: String::new(),
                    tool_calls: Vec::new(),
                    attempts: 1,
                });
            }
            let step = self
                .steps
                .lock()
                .expect("steps")
                .pop_front()
                .unwrap_or(Step::Answer(Report::Measured(1_000)));
            let (calls, report, text, finish_reason) = match step {
                Step::Answer(report) => (
                    Vec::new(),
                    report,
                    "the answer".to_string(),
                    FinishReason::Stop,
                ),
                Step::Read(path, report) => (
                    vec![ToolCallDraft {
                        call_index: 0,
                        tool_name: "fs.read".to_string(),
                        arguments: json!({ "path": pet_kernel::paths::display_path(&path) }),
                    }],
                    report,
                    String::new(),
                    FinishReason::ToolUse,
                ),
                Step::UnknownTool(report) => (
                    vec![ToolCallDraft {
                        call_index: 0,
                        tool_name: "no.such.tool".to_string(),
                        arguments: json!({ "question": "the tool that does not exist" }),
                    }],
                    report,
                    String::new(),
                    FinishReason::ToolUse,
                ),
                // The answer was cut off at the output ceiling: text arrived, so the loop asks
                // for the rest instead of failing the turn.
                Step::CutOff(text, report) => {
                    (Vec::new(), report, text.to_string(), FinishReason::Length)
                }
            };
            let usage = match report {
                Report::Measured(input) => Usage::reported(input, 20),
                Report::Missing => {
                    Usage::missing(pet_kernel::ports::USAGE_MISSING_PROVIDER_DID_NOT_REPORT)
                }
            };
            if !text.is_empty() {
                sink.on_text(&text);
            }
            for call in &calls {
                sink.on_tool_call(call.clone());
            }
            sink.on_usage(usage.clone());
            Ok(ProviderOutcome {
                finish_reason,
                usage,
                text,
                reasoning: String::new(),
                tool_calls: calls,
                attempts: 1,
            })
        })
    }
}

/// Whether this request is the loop asking the model to write a cut's summary.
fn is_summary_request(request: &ProviderRequest) -> bool {
    request
        .messages
        .iter()
        .any(|message| message.text.contains(pet_context::SUMMARY_REQUEST_RULE))
}

fn temp_root(label: &str) -> PathBuf {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-composition-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn identity() -> Identity {
    Identity::new(
        "profile:composition",
        "instance:composition",
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
}

struct Fixture {
    root: PathBuf,
    harness: Arc<Harness>,
    seen: Arc<Mutex<Vec<SeenRequest>>>,
}

impl Fixture {
    fn new(label: &str, steps: Vec<Step>, max_model_requests: u64) -> Fixture {
        Fixture::with_limits(
            label,
            steps,
            max_model_requests,
            ModelLimits {
                context_window: WINDOW,
                max_output_tokens: RESERVE,
            },
        )
    }

    fn with_limits(
        label: &str,
        steps: Vec<Step>,
        max_model_requests: u64,
        limits: ModelLimits,
    ) -> Fixture {
        Fixture::build(
            label,
            steps,
            max_model_requests,
            limits,
            ModelCapabilities::from_limits(limits),
        )
    }

    /// The same fixture with a model that **declares** what it can do. The three states are the
    /// wire decisions this harness takes per request (`tool_calling` decides whether a round
    /// attaches the tool table), so a test about a request's tool table has to state them.
    fn build(
        label: &str,
        steps: Vec<Step>,
        max_model_requests: u64,
        limits: ModelLimits,
        capabilities: ModelCapabilities,
    ) -> Fixture {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        std::fs::write(workspace.join("input.txt"), "the input the model reads").expect("seed");
        let seen = Arc::new(Mutex::new(Vec::new()));
        let provider = Arc::new(StatedProvider {
            steps: Mutex::new(steps.into()),
            seen: seen.clone(),
            limits,
            capabilities,
        });
        let mut config = HarnessConfig::new(root.join("store"), workspace);
        config.profile_id = "profile:composition".to_string();
        config.instance_id = "instance:composition".to_string();
        config.instance_epoch = 1;
        config.loop_config.budget.max_model_requests = Some(max_model_requests);
        let harness = Arc::new(
            Harness::open(config)
                .expect("open the harness")
                .with_workflow(ApprovalPolicy::Allow)
                .with_provider(provider),
        );
        Fixture {
            root,
            harness,
            seen,
        }
    }

    async fn run_turn(&self, ordinal: usize) -> Value {
        self.run_turn_with(ordinal, json!({ "text": format!("task {ordinal}") }))
            .await
    }

    async fn run_turn_with(&self, ordinal: usize, payload: Value) -> Value {
        let identity = identity();
        let submission = format!("submission:composition-{ordinal}");
        let receipt = match self.harness.accept(&identity, &submission, &payload, None) {
            Ok(AcceptOutcome::New(receipt)) | Ok(AcceptOutcome::Duplicate(receipt)) => receipt,
            other => panic!("unexpected accept outcome: {other:?}"),
        };
        self.harness
            .start_turn(&identity, &receipt, &submission, &payload)
            .expect("the turn starts")
            .expect("the harness names its turn");
        let deadline = Instant::now() + Duration::from_secs(60);
        while Instant::now() < deadline {
            if self.harness.running_turn(SESSION, BRANCH).is_none() {
                let usage = self
                    .harness
                    .turn_usage(SESSION, BRANCH, None, 64)
                    .expect("usage query")
                    .expect("the turn has a terminal");
                return serde_json::to_value(usage).expect("the usage ledger serializes");
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        panic!("the branch still claims a running turn");
    }

    fn seen(&self) -> Vec<SeenRequest> {
        self.seen.lock().expect("seen").clone()
    }

    fn cleanup(self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

/// The submission the image tests send: one attachment that is not a readable image, so the
/// prompt states it instead of carrying it. That is the placeholder this file is about.
fn attachment_payload(text: &str) -> Value {
    json!({
        "text": text,
        "attachments": [{ "kind": "image", "path": "input.txt", "bytes": 24 }],
    })
}

// ---------------------------------------------------------------------------
// Reading the rows
// ---------------------------------------------------------------------------

fn load_schema(name: &str) -> Value {
    let path = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(|path| path.parent())
        .expect("workspace root")
        .join("contracts")
        .join(name);
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("cannot read {}: {error}", path.display()));
    serde_json::from_str(&text).unwrap_or_else(|error| panic!("{}: {error}", path.display()))
}

/// Every row is validated against the **shipped** events schema: the ipc contract returns these
/// as opaque objects, so this is where the two shapes are held together.
fn usage_block_validator() -> jsonschema::Validator {
    let events = load_schema("events.schema.json");
    let block_schema = json!({
        "$ref": "#/$defs/usageBlock",
        "$defs": events["$defs"].clone(),
    });
    jsonschema::validator_for(&block_schema).expect("usageBlock compiles")
}

fn assert_valid(validator: &jsonschema::Validator, row: &Value) {
    let errors: Vec<String> = validator
        .iter_errors(row)
        .map(|error| format!("{error} at {}", error.instance_path))
        .collect();
    assert!(
        errors.is_empty(),
        "the row is not a valid usageBlock:\n{}\nrow: {}",
        errors.join("\n"),
        serde_json::to_string_pretty(row).unwrap_or_default()
    );
}

fn rows(ledger: &Value) -> &Vec<Value> {
    ledger["requests"].as_array().expect("rows")
}

fn only_row(ledger: &Value) -> &Value {
    let rows = rows(ledger);
    assert_eq!(rows.len(), 1, "one request, one row: {ledger}");
    &rows[0]
}

/// What the six parts of a composition add up to, computed here rather than taken on trust.
fn stated_total(composition: &Value) -> u64 {
    [
        "systemPromptTokens",
        "toolSchemaTokens",
        "protocolOverheadTokens",
        "prefixTokens",
        "dynamicTailTokens",
        "extraTokens",
    ]
    .iter()
    .map(|key| composition[key].as_u64().unwrap_or_else(|| panic!("{key}")))
    .sum()
}

/// The prompt a row describes **is** the prompt the provider received.
///
/// `estimatedInputTokens` splits into the tool charge and everything that is messages; the
/// message half has to price exactly the messages on the wire, with the estimator the assembler
/// itself uses. `extraTokens` is only for post-assembly extras the assembly never saw (an
/// image payload, a nudge), never a second charge for a pair already inside `messages`. A
/// refused call's durable synthetic `tool_result` pair is part of the assembly's messages, so
/// its text is inside the message half above and `extraTokens` stays zero for it.
fn assert_the_row_sizes_the_request_that_was_sent(row: &Value, request: &SeenRequest) {
    let composition = &row["contextComposition"];
    assert!(
        composition.is_object(),
        "a booked request states what its prompt was made of: {row}"
    );
    let total = composition["estimatedInputTokens"]
        .as_u64()
        .unwrap_or_else(|| panic!("estimatedInputTokens: {composition}"));
    let tools = composition["toolSchemaTokens"]
        .as_u64()
        .unwrap_or_else(|| panic!("toolSchemaTokens: {composition}"));
    assert_eq!(
        total,
        stated_total(composition),
        "the parts are a split of the total, not a second account: {composition}"
    );
    let sent = pet_context::message_tokens(&request.messages);
    assert_eq!(
        total - tools,
        sent,
        "the message half of the account must price exactly the messages the endpoint \
         received ({sent}), not a subset of them: {composition}\nmessages: {:#?}",
        request.messages
    );
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

/// An ordinary round: the composition is a **split of one estimate**, and it names the tool
/// table as attached because the request really carried it.
#[tokio::test(flavor = "multi_thread")]
async fn a_round_states_a_split_that_adds_up_and_names_its_tool_table_as_attached() {
    let fixture = Fixture::new("round", vec![Step::Answer(Report::Measured(12_000))], 4);
    let ledger = fixture.run_turn(1).await;
    let row = only_row(&ledger);
    let composition = &row["contextComposition"];

    assert_eq!(composition["windowTokens"], json!(WINDOW));
    assert_eq!(
        composition["reservedOutputTokens"],
        json!(RESERVE),
        "the room the answer was given out of the window: {composition}"
    );
    assert_eq!(composition["toolSchemaBasis"], json!("attached"));
    assert!(
        composition["toolSchemaTokens"].as_u64().unwrap_or(0) > 0,
        "the round really attaches the turn's declarations: {composition}"
    );
    assert!(
        composition["systemPromptTokens"].as_u64().unwrap_or(0) > 0,
        "the system prompt is part of the prompt: {composition}"
    );
    assert!(
        composition["protocolOverheadTokens"].as_u64().unwrap_or(0) >= 4,
        "every message carries an envelope: {composition}"
    );
    assert_eq!(
        composition["measured"]["inputTokens"], row["inputTokens"],
        "a report supersedes the estimate and says so in its own field: {row}"
    );
    assert_eq!(
        composition["estimatorVersion"],
        json!("pet-context-class3-v1"),
        "a number that cannot name its estimator cannot be re-derived: {composition}"
    );

    // The request really asked for the room the composition claims, and the prompt it carried
    // is the prompt the composition priced.
    let seen = fixture.seen();
    assert_eq!(seen.len(), 1, "{seen:?}");
    assert_eq!(
        seen[0].max_tokens, RESERVE,
        "the composition's reserved output is the request's own ceiling"
    );
    assert_the_row_sizes_the_request_that_was_sent(row, &seen[0]);
    // The environment is assembled history. No placeholder, replay or image was appended.
    let appended = seen[0].messages.last().expect("the environment line");
    assert!(
        appended.text.starts_with("[environment]"),
        "the one appended block is the environment line: {}",
        appended.text
    );
    assert_eq!(
        composition["extraTokens"],
        json!(0),
        "the assembled environment must not be charged twice: {composition}"
    );

    let validator = usage_block_validator();
    assert_valid(&validator, row);
    fixture.cleanup();
}

/// An image the model cannot take is **stated** in the prompt instead of sent. That statement
/// is text on the wire, so it is part of the prompt the budget decided on — not a decoration
/// the estimate may leave out.
#[tokio::test(flavor = "multi_thread")]
async fn a_placeholder_that_says_the_image_was_not_sent_is_in_the_prompt_it_sizes() {
    let fixture = Fixture::new(
        "placeholder",
        vec![Step::Answer(Report::Measured(5_000))],
        4,
    );
    let ledger = fixture
        .run_turn_with(1, attachment_payload("look at the picture"))
        .await;
    let row = only_row(&ledger);
    let seen = fixture.seen();
    assert_eq!(seen.len(), 1, "{seen:?}");
    assert!(
        seen[0]
            .messages
            .iter()
            .any(|message| message.text.contains("[image not sent")),
        "the request really carries the placeholder: {:#?}",
        seen[0].messages
    );
    assert!(
        row["contextComposition"]["extraTokens"]
            .as_u64()
            .unwrap_or(0)
            > 0,
        "the placeholder is a charge the assembly never saw: {row}"
    );
    assert_the_row_sizes_the_request_that_was_sent(row, &seen[0]);
    fixture.cleanup();
}

/// Counts how many times one refused call appears as an assistant `tool_calls` entry.
fn refused_call_count(messages: &[ChatMessage], tool_name: &str) -> usize {
    messages
        .iter()
        .flat_map(|message| message.tool_calls.iter())
        .filter(|call| call.name == tool_name)
        .count()
}

/// Asserts the refused call appears as exactly one closed pair with `{}` safe arguments and
/// no raw refused arguments anywhere in the request messages.
fn assert_refused_pair_once(messages: &[ChatMessage], tool_name: &str, raw_arg_needle: &str) {
    assert_eq!(
        refused_call_count(messages, tool_name),
        1,
        "refused call must be replayed exactly once in this request: {messages:#?}"
    );
    let call = messages
        .iter()
        .flat_map(|message| message.tool_calls.iter())
        .find(|call| call.name == tool_name)
        .expect("refused call present");
    assert_eq!(
        call.arguments, "{}",
        "replay uses safe empty arguments, never raw refused arguments: {call:?}"
    );
    let answers: Vec<&ChatMessage> = messages
        .iter()
        .filter(|message| message.role == Role::Tool && message.tool_call_id == call.id)
        .collect();
    assert_eq!(
        answers.len(),
        1,
        "refused call has exactly one paired tool answer: {messages:#?}"
    );
    assert!(!answers[0].text.trim().is_empty());
    for message in messages {
        assert!(
            !message.text.contains(raw_arg_needle),
            "raw refused argument text leaked into message body: {message:#?}"
        );
        for other in &message.tool_calls {
            assert!(
                !other.arguments.contains(raw_arg_needle),
                "raw refused argument leaked into tool call: {other:?}"
            );
        }
    }
    // Every tool answer in the request resolves a preceding call (no orphan/duplicated answer).
    for (index, message) in messages.iter().enumerate() {
        if message.role != Role::Tool {
            continue;
        }
        let open_before: usize = messages[..index]
            .iter()
            .filter(|prior| prior.role == Role::Assistant)
            .flat_map(|prior| prior.tool_calls.iter())
            .filter(|prior_call| prior_call.id == message.tool_call_id)
            .count();
        let answered_up_to: usize = messages[..=index]
            .iter()
            .filter(|prior| prior.role == Role::Tool && prior.tool_call_id == message.tool_call_id)
            .count();
        assert_eq!(
            open_before, 1,
            "tool answer {} must refer to one declared call: {messages:#?}",
            message.tool_call_id
        );
        assert_eq!(
            answered_up_to, 1,
            "call {} must have exactly one answer, not duplicates: {messages:#?}",
            message.tool_call_id
        );
    }
}

/// Message token charge after removing the refused pair's two sides.
fn message_tokens_without_refused_pair(messages: &[ChatMessage], tool_name: &str) -> u64 {
    let call_id = messages
        .iter()
        .flat_map(|message| message.tool_calls.iter())
        .find(|call| call.name == tool_name)
        .map(|call| call.id.clone())
        .expect("refused call id");
    let mut reduced: Vec<ChatMessage> = Vec::new();
    for message in messages {
        if message.role == Role::Tool && message.tool_call_id == call_id {
            continue;
        }
        let mut copy = message.clone();
        if message.role == Role::Assistant {
            copy.tool_calls.retain(|call| call.id != call_id);
            if copy.tool_calls.is_empty() && copy.text.trim().is_empty() {
                continue;
            }
        }
        reduced.push(copy);
    }
    pet_context::message_tokens(&reduced)
}

/// A refused call is durable (`unpaired_synthetic` `tool_result`, never a `tool_call` record)
/// and `pet-context` pairs it into every later round, the next turn and the budget estimate.
#[tokio::test(flavor = "multi_thread")]
async fn a_replayed_rejection_is_in_the_prompt_it_sizes() {
    let input = PathBuf::from("input.txt");
    let raw_arg_needle = "the tool that does not exist";
    let fixture = Fixture::new(
        "rejected",
        vec![
            Step::UnknownTool(Report::Measured(4_000)),
            Step::Read(input, Report::Measured(4_100)),
            Step::Answer(Report::Measured(4_400)),
            Step::Answer(Report::Measured(4_400)),
        ],
        6,
    );
    let ledger = fixture.run_turn(1).await;
    fixture.run_turn(2).await;
    let seen = fixture.seen();
    assert_eq!(
        seen.len(),
        4,
        "turn 1 rounds 1-3 plus one next-turn request: {seen:?}"
    );
    for round_request in &seen[1..] {
        assert_refused_pair_once(&round_request.messages, "no.such.tool", raw_arg_needle);
    }
    assert_refused_pair_once(&seen[3].messages, "no.such.tool", raw_arg_needle);

    let ledger_rows = rows(&ledger);
    assert_eq!(
        ledger_rows.len(),
        3,
        "turn 1 booked three model requests: {ledger}"
    );
    for index in [1, 2] {
        let row = &ledger_rows[index];
        let composition = &row["contextComposition"];
        assert_the_row_sizes_the_request_that_was_sent(row, &seen[index]);
        assert_eq!(
            composition["extraTokens"],
            json!(0),
            "the refusal pair is already inside the assembly estimate, never double-charged as extraTokens: {row}"
        );
        let sent_message_tokens = pet_context::message_tokens(&seen[index].messages);
        let without_pair =
            message_tokens_without_refused_pair(&seen[index].messages, "no.such.tool");
        assert!(
            sent_message_tokens > without_pair,
            "the refusal pair carries real tokens inside the assembly message account: with={sent_message_tokens}, without={without_pair}"
        );
    }

    let events = fixture
        .harness
        .store()
        .read_all_events(SESSION, BRANCH)
        .expect("read session branch events");
    assert!(
        !events
            .iter()
            .any(|e| e.category == Category::ToolCall && e.payload["toolName"] == "no.such.tool"),
        "a pre-operation refusal never writes a Category::ToolCall record"
    );
    let synthetic_rows: Vec<&Value> = events
        .iter()
        .filter(|e| {
            e.category == Category::ToolResult
                && e.payload["pairState"] == "unpaired_synthetic"
                && e.payload["toolName"] == "no.such.tool"
        })
        .map(|e| &e.payload)
        .collect();
    assert_eq!(
        synthetic_rows.len(),
        1,
        "exactly one durable synthetic refusal result backs all replays: {synthetic_rows:?}"
    );
    assert_eq!(synthetic_rows[0]["outcome"], json!("not_started"));
    for payload in &synthetic_rows {
        let serialized = serde_json::to_string(payload).expect("serialize payload");
        assert!(
            !serialized.contains(raw_arg_needle),
            "raw refused arguments never enter the durable synthetic result payload: {payload}"
        );
    }
    fixture.cleanup();
}

/// Both decorations on one request: each is charged once, and the two together are still exactly
/// the messages the endpoint received — no double count, no missing pair.
#[tokio::test(flavor = "multi_thread")]
async fn a_placeholder_and_a_replayed_rejection_are_counted_once_together() {
    let placeholder_only =
        Fixture::new("both-probe", vec![Step::Answer(Report::Measured(5_000))], 4);
    placeholder_only
        .run_turn_with(1, attachment_payload("look at the picture"))
        .await;
    let placeholder_tokens = placeholder_only.seen()[0].messages.len();
    placeholder_only.cleanup();

    let fixture = Fixture::new(
        "both",
        vec![
            Step::UnknownTool(Report::Measured(4_000)),
            Step::Answer(Report::Measured(4_400)),
        ],
        4,
    );
    let ledger = fixture
        .run_turn_with(1, attachment_payload("look at the picture"))
        .await;
    let seen = fixture.seen();
    assert_eq!(seen.len(), 2, "{seen:?}");
    assert!(
        seen[1]
            .messages
            .iter()
            .any(|message| message.text.contains("[image not sent")),
        "the placeholder rides the second request too: {:#?}",
        seen[1].messages
    );
    assert!(
        seen[1].messages.len() > placeholder_tokens,
        "the replayed pair is on top of the placeholder: {:#?}",
        seen[1].messages
    );
    let second = &rows(&ledger)[1];
    assert_the_row_sizes_the_request_that_was_sent(second, &seen[1]);
    fixture.cleanup();
}

/// A **finalization** withholds the tools, so the prompt's charge for the turn's table is not
/// what the request attached. The row keeps the number — it is inside the estimate the budget
/// used — and says with its basis that it is not on the wire.
#[tokio::test(flavor = "multi_thread")]
async fn a_request_that_attaches_no_tools_states_an_assembly_charge_instead_of_attached_schema() {
    // One request for the round: it asks for a tool, the budget is then spent, and the wrap-up
    // (the finalization that withholds the tools) is the turn's delivery.
    let input = PathBuf::from("input.txt");
    let fixture = Fixture::new(
        "finalization",
        vec![
            Step::Read(input, Report::Measured(10_000)),
            Step::Answer(Report::Measured(2_000)),
        ],
        1,
    );
    let ledger = fixture.run_turn(1).await;
    let rows = rows(&ledger);
    assert_eq!(rows.len(), 2, "a round and the wrap-up: {ledger}");
    assert_eq!(rows[0]["requestKind"], json!("planner"));
    assert_eq!(rows[1]["requestKind"], json!("finalization"));

    let round = &rows[0]["contextComposition"];
    let wrap_up = &rows[1]["contextComposition"];
    assert_eq!(round["toolSchemaBasis"], json!("attached"));
    assert_eq!(
        wrap_up["toolSchemaBasis"],
        json!("assembly_charge"),
        "the wrap-up attaches no tools, so its table number is a charge and not a count: \
         {wrap_up}"
    );
    assert!(
        wrap_up["toolSchemaTokens"].as_u64().unwrap_or(0) > 0,
        "the charge stays: it is inside the estimate the prompt was measured against: {wrap_up}"
    );
    assert_eq!(
        wrap_up["estimatedInputTokens"],
        json!(stated_total(wrap_up)),
        "the basis changes no arithmetic: {wrap_up}"
    );

    // The provider saw exactly that: declarations on the round, none on the wrap-up. Without
    // this the assertion above would only be agreeing with the code under test.
    let seen = fixture.seen();
    assert_eq!(seen.len(), 2, "{seen:?}");
    assert!(seen[0].tools > 0, "the round attached a tool table");
    assert_eq!(seen[1].tools, 0, "the wrap-up attached none: {seen:?}");
    assert_eq!(
        wrap_up["reservedOutputTokens"],
        json!(seen[1].max_tokens),
        "the composition states the ceiling the request really asked for"
    );
    assert_the_row_sizes_the_request_that_was_sent(&rows[1], &seen[1]);

    let validator = usage_block_validator();
    for row in rows {
        assert_valid(&validator, row);
    }
    fixture.cleanup();
}

/// The three states a request's tool table can be in, in one place.
fn tool_calling(state: CapabilityState) -> ModelCapabilities {
    ModelCapabilities::declared(
        ModelLimits {
            context_window: WINDOW,
            max_output_tokens: RESERVE,
        },
        CapabilityState::Unknown,
        state,
        CapabilityState::Unknown,
    )
}

/// A **length finalization** asks the model for words: "Do not call tools" is in the prompt it
/// sends, so it must not carry the turn's tool table — and the row must therefore say the table
/// it was charged for is an `assembly_charge`, not declarations that reached the endpoint.
///
/// This is a real regression, found against a real binary: the length path passed the model's
/// tool-calling capability into the `offer_tools` slot, so a model that *can* call tools got a
/// finalization with the whole table attached (`basis=attached`, `tools=10035`) while the same
/// request's own prompt told it not to call any.
#[tokio::test(flavor = "multi_thread")]
async fn a_length_finalization_asks_for_words_and_states_the_tool_table_as_a_charge() {
    let fixture = Fixture::build(
        "length-finalization",
        vec![
            Step::CutOff("half an ans", Report::Measured(10_000)),
            Step::Answer(Report::Measured(2_000)),
        ],
        4,
        ModelLimits {
            context_window: WINDOW,
            max_output_tokens: RESERVE,
        },
        tool_calling(CapabilityState::Supported),
    );
    let ledger = fixture.run_turn(1).await;
    let rows = rows(&ledger);
    assert_eq!(
        rows.len(),
        2,
        "the cut-off round and the request for the rest: {ledger}"
    );
    assert_eq!(rows[0]["requestKind"], json!("planner"), "{ledger}");
    assert_eq!(rows[1]["requestKind"], json!("finalization"), "{ledger}");

    let seen = fixture.seen();
    assert_eq!(seen.len(), 2, "{seen:?}");
    assert!(
        seen[0].tools > 0,
        "the round attached the table it was offered: {seen:?}"
    );
    assert!(
        seen[1]
            .messages
            .iter()
            .any(|message| message.text.contains("Do not call tools")),
        "the finalization asks for words: {:#?}",
        seen[1].messages
    );
    assert_eq!(
        seen[1].tools, 0,
        "a request that tells the model not to call tools carries no tool declarations: {seen:?}"
    );

    let finalization = &rows[1]["contextComposition"];
    assert_eq!(
        finalization["toolSchemaBasis"],
        json!("assembly_charge"),
        "the table it was charged for is a charge, not declarations that reached the          endpoint: {finalization}"
    );
    assert!(
        finalization["toolSchemaTokens"].as_u64().unwrap_or(0) > 0,
        "the charge stays — it is inside the estimate the answer ceiling was decided on:          {finalization}"
    );
    assert!(
        finalization["extraTokens"].as_u64().unwrap_or(0) > 0,
        "the continuation nudge is a message this request sends: {finalization}"
    );
    // The round really did attach, and the two requests are two different answers about the
    // same table: one `attached`, one `assembly_charge`.
    assert_eq!(
        rows[0]["contextComposition"]["toolSchemaBasis"],
        json!("attached")
    );
    assert_eq!(
        rows[0]["contextComposition"]["toolSchemaTokens"], finalization["toolSchemaTokens"],
        "the same table is charged on both requests, and only the basis differs: {ledger}"
    );
    assert_the_row_sizes_the_request_that_was_sent(&rows[1], &seen[1]);

    let validator = usage_block_validator();
    for row in rows {
        assert_valid(&validator, row);
    }
    fixture.cleanup();
}

/// The round a model that can call tools makes still attaches the table, and its row still says
/// `attached`: the fix above must not turn every request into a charge.
#[tokio::test(flavor = "multi_thread")]
async fn a_round_that_can_call_tools_still_states_the_table_as_attached() {
    let fixture = Fixture::build(
        "round-attached",
        vec![Step::Answer(Report::Measured(3_000))],
        4,
        ModelLimits {
            context_window: WINDOW,
            max_output_tokens: RESERVE,
        },
        tool_calling(CapabilityState::Supported),
    );
    let ledger = fixture.run_turn(1).await;
    let row = only_row(&ledger);
    let seen = fixture.seen();
    assert!(seen[0].tools > 0, "the round attaches the table: {seen:?}");
    assert_eq!(
        row["contextComposition"]["toolSchemaBasis"],
        json!("attached"),
        "{row}"
    );
    // The environment line is already charged as history.
    let appended = seen[0].messages.last().expect("the environment line");
    assert!(
        appended.text.starts_with("[environment]"),
        "the one appended block is the environment line: {}",
        appended.text
    );
    assert_eq!(row["contextComposition"]["extraTokens"], json!(0), "{row}");
    assert_the_row_sizes_the_request_that_was_sent(row, &seen[0]);
    fixture.cleanup();
}

/// A model that cannot call tools attaches none, and the row says the table it was charged for is
/// an `assembly_charge` — the state this file already covered for a finalization, now pinned on
/// the ordinary round so the fix above cannot be satisfied by breaking this one.
#[tokio::test(flavor = "multi_thread")]
async fn a_round_of_a_model_that_cannot_call_tools_states_an_assembly_charge() {
    let fixture = Fixture::build(
        "round-text-only",
        vec![Step::Answer(Report::Measured(3_000))],
        4,
        ModelLimits {
            context_window: WINDOW,
            max_output_tokens: RESERVE,
        },
        tool_calling(CapabilityState::Unsupported),
    );
    let ledger = fixture.run_turn(1).await;
    let row = only_row(&ledger);
    let seen = fixture.seen();
    assert_eq!(seen[0].tools, 0, "no declarations are attached: {seen:?}");
    assert_eq!(
        row["contextComposition"]["toolSchemaBasis"],
        json!("assembly_charge"),
        "{row}"
    );
    assert!(
        row["contextComposition"]["toolSchemaTokens"]
            .as_u64()
            .unwrap_or(0)
            > 0,
        "the assembly still charged the turn's table: {row}"
    );
    assert_the_row_sizes_the_request_that_was_sent(row, &seen[0]);
    fixture.cleanup();
}

/// A provider report is one fact and the estimate beside it is another: the row states both,
/// and a report **larger than the declared window** is stated as larger rather than clamped.
#[tokio::test(flavor = "multi_thread")]
async fn a_report_larger_than_the_window_is_stated_as_larger_rather_than_clamped() {
    let reported = WINDOW + 9_000;
    let fixture = Fixture::new(
        "overflow",
        vec![Step::Answer(Report::Measured(reported))],
        4,
    );
    let ledger = fixture.run_turn(1).await;
    let row = only_row(&ledger);
    let composition = &row["contextComposition"];

    assert_eq!(composition["windowTokens"], json!(WINDOW));
    assert_eq!(
        composition["measured"]["inputTokens"],
        json!(reported),
        "an occupancy over 100 % is the honest answer, not a clamped one: {composition}"
    );
    assert!(
        composition["measured"]["inputTokens"]
            .as_u64()
            .expect("measured")
            > composition["windowTokens"].as_u64().expect("window"),
        "the overrun has to be visible as an overrun: {composition}"
    );
    assert_eq!(
        row["inputTokens"],
        json!(reported),
        "the row's own measurement is the provider's number"
    );
    assert!(
        composition["estimatedInputTokens"]
            .as_u64()
            .expect("estimate")
            < reported,
        "the estimate is what the build thought; the measurement is what happened: {composition}"
    );

    let validator = usage_block_validator();
    assert_valid(&validator, row);
    fixture.cleanup();
}

/// A request the endpoint never reported on claims **no** measurement: the estimate is stated
/// as an estimate, and the row's zero token fields stay zero — an absence is not a number.
#[tokio::test(flavor = "multi_thread")]
async fn an_unreported_request_states_its_estimate_and_no_measured_input() {
    let fixture = Fixture::new("unreported", vec![Step::Answer(Report::Missing)], 4);
    let ledger = fixture.run_turn(1).await;
    let row = only_row(&ledger);
    let composition = &row["contextComposition"];

    assert_eq!(row["usageSource"], json!("provider_missing"), "{row}");
    assert_eq!(row["inputTokens"], json!(0));
    assert_eq!(row["totalTokens"], json!(0));
    assert_eq!(
        composition["measured"],
        Value::Null,
        "nothing was measured, so nothing may be reported as measured: {composition}"
    );
    assert!(
        composition["estimatedInputTokens"].as_u64().unwrap_or(0) > 0,
        "the prompt was assembled and its size is known even without a report: {composition}"
    );
    assert_eq!(
        composition["estimatedInputTokens"],
        json!(stated_total(composition))
    );

    let validator = usage_block_validator();
    assert_valid(&validator, row);
    fixture.cleanup();
}

/// An old row — one written before this field existed — is still a valid row, and the row that
/// carries a composition is valid too. Both are checked against the shipped schema, which is
/// the only place the two versions are held together.
#[tokio::test(flavor = "multi_thread")]
async fn a_row_written_before_the_field_existed_is_still_a_valid_row() {
    let fixture = Fixture::new("legacy", vec![Step::Answer(Report::Measured(9_000))], 4);
    let ledger = fixture.run_turn(1).await;
    let row = only_row(&ledger);

    let validator = usage_block_validator();
    assert_valid(&validator, row);

    let mut legacy = row.clone();
    legacy
        .as_object_mut()
        .expect("a row is an object")
        .remove("contextComposition");
    assert!(
        legacy.get("contextComposition").is_none(),
        "the legacy row really lacks the field"
    );
    assert_valid(&validator, &legacy);

    fixture.cleanup();
}

// ---------------------------------------------------------------------------
// The summary ask
// ---------------------------------------------------------------------------

fn digest(seed: char) -> String {
    format!("sha256:{}", seed.to_string().repeat(64))
}

fn reference(preview: &str) -> Value {
    let digest = digest('b');
    json!({
        "blobId": format!("blob:{digest}"),
        "digest": digest,
        "totalBytes": preview.len() as u64,
        "preview": preview,
        "durability": "fsynced",
        "reachable": true,
    })
}

fn seeded_body(label: &str, seed: u64) -> String {
    format!("{label} {seed} {}", "x".repeat(1_200))
}

/// Twenty turns of history, written the way a previous process would have left them.
fn seed_turns(harness: &Harness, turns: u64) -> u64 {
    let mut events = Vec::new();
    for turn in 0..turns {
        let turn_id = format!("turn:seed{}", turn + 1);
        let id = identity().with_turn(&turn_id);
        let task = seeded_body("seeded task", turn + 1);
        events.push(NewEvent::new(
            format!("event:seed{}-user", turn + 1),
            Category::UserIntent,
            &id,
            json!({
                "submissionId": format!("submission:seed{}", turn + 1),
                "acceptanceReceiptRef": format!("receipt:seed{}", turn + 1),
                "intentKind": "user_message",
                "sourceKind": "cli",
                "payloadDigest": digest('a'),
                "canonicalizationVersion": "g1-cjson-v1",
                "contentRef": reference(&task),
            }),
        ));
        events.push(NewEvent::new(
            format!("event:seed{}-answer", turn + 1),
            Category::ModelMessage,
            &id,
            json!({
                "requestId": format!("request:seed{}", turn + 1),
                "providerId": "test-composition",
                "modelId": "test-composition-model",
                "finishReason": "stop",
                "blocks": [{"kind": "text", "text": seeded_body("seeded answer", turn + 1)}],
            }),
        ));
    }
    let written = harness.store().append_events(events).expect("seed events");
    let last = written
        .iter()
        .map(|event| event.sequence)
        .max()
        .unwrap_or(0);
    harness
        .store()
        .publish_through(SESSION, BRANCH, last)
        .expect("publish the seed");
    last
}

/// A summary ask is a request like any other: the conversation's stable system prefix, then the
/// frozen material, and no tool table. Its size is what the budget decides the answer ceiling on,
/// so the composition and the budget have to be the same number — and that number counts both
/// messages' envelopes.
#[tokio::test(flavor = "multi_thread")]
async fn a_summary_ask_is_sized_by_the_same_estimate_that_budgets_it() {
    let fixture = Fixture::with_limits(
        "summary",
        vec![Step::Answer(Report::Measured(2_000))],
        4,
        ONE_CUT,
    );
    seed_turns(&fixture.harness, 20);
    let ledger = fixture.run_turn(1).await;
    let kinds: Vec<&str> = rows(&ledger)
        .iter()
        .map(|row| row["requestKind"].as_str().unwrap_or_default())
        .collect();
    assert!(
        kinds.contains(&"compaction"),
        "the fold asked the model for its summary: {kinds:?}\n{ledger}"
    );

    let seen = fixture.seen();
    let summary_index = seen
        .iter()
        .position(|request| {
            request
                .messages
                .iter()
                .any(|message| message.text.contains(pet_context::SUMMARY_REQUEST_RULE))
        })
        .expect("the summary ask went out");
    let summary = &seen[summary_index];
    let row = rows(&ledger)
        .iter()
        .find(|row| row["requestKind"] == json!("compaction"))
        .expect("the summary's own row");

    assert_eq!(summary.messages.len(), 2, "{:#?}", summary.messages);
    assert_eq!(summary.messages[0].role, Role::System);
    assert_eq!(summary.messages[1].role, Role::User);
    let priced = pet_context::message_tokens(&summary.messages);
    let system_only = pet_context::estimate_tokens(&summary.messages[0].text);
    let material_only = pet_context::estimate_tokens(&summary.messages[1].text);
    let text_only = system_only + material_only;
    assert_eq!(
        priced - text_only,
        2 * pet_context::MESSAGE_ENVELOPE_TOKENS,
        "the system prefix and the material carry one envelope each: {} vs {text_only}",
        priced
    );

    // The ask's usage is unreported, so the row's `estimated` charge **is** the prompt estimate
    // the budget used for it. Both sides have to be the same number.
    assert_eq!(
        row["usageSource"],
        json!("provider_missing"),
        "the summary's report is stated as absent: {row}"
    );
    assert_eq!(
        row["estimated"]["inputTokens"],
        json!(priced),
        "the budget's prompt estimate and the composition must price the same messages: {row}"
    );
    assert_eq!(
        row["contextComposition"]["estimatedInputTokens"],
        json!(priced),
        "the composition is the same account, not a second opinion: {row}"
    );
    assert_eq!(
        row["contextComposition"]["toolSchemaTokens"],
        json!(0),
        "the summary ask attaches no tool table of its own: {row}"
    );
    assert_eq!(
        row["contextComposition"]["systemPromptTokens"],
        json!(system_only),
        "the reused system prefix is stated as the system prompt: {row}"
    );
    assert_eq!(
        row["contextComposition"]["dynamicTailTokens"],
        json!(material_only),
        "the tail is the frozen material that follows the system prefix: {row}"
    );

    let validator = usage_block_validator();
    for row in rows(&ledger) {
        assert_valid(&validator, row);
    }
    fixture.cleanup();
}
