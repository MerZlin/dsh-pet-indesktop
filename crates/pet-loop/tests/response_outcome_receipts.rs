//! Whether an ordinary round's reply may record a model message and confirm the async inputs
//! it carried depends on whether the endpoint **served** the request, not on whether the
//! provider returned `Ok`.
//!
//! A `ProviderOutcome` can carry a failure as an ordinary value: `finish_reason` says `error`,
//! `content_filter` or `cancelled`. A served reply's model-message record and the receipt
//! acknowledgement say "the model read what this request carried", so such a reply makes
//! neither and the input stays pending — while text already streamed before a failure/cancel
//! is persisted only as an explicitly marked partial `ModelMessage` (its own non-served
//! `finishReason`, never delivered and never confirming a receipt). A `length` cut is served: its text is the prefix the
//! continuation builds on. A `ProviderError` is a different shape of the same outcome and is
//! checked separately, so the two are never conflated.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use pet_kernel::event::Category;
use pet_kernel::ports::{
    BoxFut, CapabilityState, ChildAdoption, ChildResultSource, ChildTurnScope, FinishReason,
    ModelCapabilities, ModelLimits, PermissionMode, Provider, ProviderError, ProviderErrorClass,
    ProviderOutcome, ProviderRequest, ProviderSink, ToolCallDraft, Usage,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity, TerminalState};
use pet_loop::{
    LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl, TurnRequest,
    TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};

const SESSION: &str = "session:response-outcome";
const BRANCH: &str = "branch:response-outcome";
const RECEIPT: &str = "task:outcome@1";
/// What every request after the scripted one answers: a turn that can continue must be able
/// to finish, so the assertions are about the scripted reply and not about a hung loop.
const SETTLED: &str = "settled after the scripted reply";

enum Step {
    Outcome(ProviderOutcome),
    Error(ProviderError),
}

struct Scripted {
    limits: ModelLimits,
    script: Mutex<Vec<Step>>,
    requests: Mutex<Vec<ProviderRequest>>,
}

impl Scripted {
    fn new(limits: ModelLimits, script: Vec<Step>) -> Self {
        Scripted {
            limits,
            script: Mutex::new(script),
            requests: Mutex::new(Vec::new()),
        }
    }

    fn requests(&self) -> Vec<ProviderRequest> {
        self.requests.lock().expect("requests").clone()
    }
}

impl Provider for Scripted {
    fn provider_id(&self) -> &str {
        "provider:response-outcome"
    }

    fn default_model_id(&self) -> &str {
        "model:response-outcome"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(self.limits)
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        Some(ModelCapabilities::declared(
            self.limits,
            CapabilityState::Supported,
            CapabilityState::Supported,
            CapabilityState::Unknown,
        ))
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.requests
            .lock()
            .expect("requests")
            .push(request.clone());
        Box::pin(async move {
            let mut script = self.script.lock().expect("script");
            let step = if script.is_empty() {
                Step::Outcome(text(SETTLED))
            } else {
                script.remove(0)
            };
            drop(script);
            let outcome = match step {
                Step::Error(error) => return Err(error),
                Step::Outcome(outcome) => outcome,
            };
            if !outcome.text.is_empty() {
                sink.on_text(&outcome.text);
            }
            for call in &outcome.tool_calls {
                sink.on_tool_call(call.clone());
            }
            sink.on_usage(outcome.usage.clone());
            Ok(outcome)
        })
    }
}

fn text(answer: &str) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::Stop,
        usage: Usage::reported(10, 5),
        text: answer.to_string(),
        reasoning: String::new(),
        tool_calls: Vec::new(),
        attempts: 1,
    }
}

/// The async input source a parent turn reads: one finished subtask, offered until the turn
/// confirms it. The confirmation is the fact under test — not the offer.
#[derive(Default)]
struct ReadySource {
    accepted: Mutex<Vec<String>>,
}

impl ReadySource {
    fn accepted_refs(&self) -> Vec<String> {
        self.accepted.lock().expect("accepted").clone()
    }
}

impl ChildResultSource for ReadySource {
    fn adopted_for_turn(&self, _scope: &ChildTurnScope) -> Option<ChildAdoption> {
        Some(ChildAdoption {
            text: format!(
                "CHILD-RESULT {}",
                "the subtask that finished before this round".repeat(4)
            ),
            refs: vec![RECEIPT.to_string()],
        })
    }

    fn accepted(&self, _scope: &ChildTurnScope, refs: &[String]) {
        self.accepted
            .lock()
            .expect("accepted")
            .extend(refs.iter().cloned());
    }
}

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
}

impl Fixture {
    fn new(label: &str) -> Self {
        let root = std::env::temp_dir().join(format!(
            "pet-loop-response-outcome-{label}-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .expect("clock")
                .as_nanos()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        std::fs::write(workspace.join("note.txt"), "the note a tool call reads\n").expect("note");
        Fixture { root, workspace }
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }

    fn runner(
        &self,
        store: Store,
        provider: Arc<Scripted>,
        source: Arc<dyn ChildResultSource>,
    ) -> TurnRunner {
        self.runner_with_limit(store, provider, source, None)
    }

    fn runner_with_limit(
        &self,
        store: Store,
        provider: Arc<Scripted>,
        source: Arc<dyn ChildResultSource>,
        max_model_requests: Option<u64>,
    ) -> TurnRunner {
        let policy =
            PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&self.workspace), 1)
                .journal_root(&pet_kernel::paths::display_path(&self.root.join("journal")));
        let mut config = LoopConfig {
            provider_id: "provider:response-outcome".to_string(),
            model_id: "model:response-outcome".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        };
        if let Some(limit) = max_model_requests {
            config.budget.max_model_requests = Some(limit);
        }
        TurnRunner::new(
            store,
            provider,
            pet_tools::registry(&self.workspace),
            policy,
            Arc::new(ProcessVerifier::new()),
            config,
        )
        .with_child_results(source)
    }
}

fn open_store(root: &Path) -> Store {
    let store_dir = root.join("store");
    let _ = std::fs::remove_dir_all(&store_dir);
    Store::open(StoreOptions::new(
        store_dir,
        "profile:response-outcome",
        "instance:response-outcome",
        1,
    ))
    .expect("store opens")
}

fn request_for(store: &Store) -> TurnRequest {
    let content = "do the work";
    let payload = serde_json::json!({ "text": content });
    let identity = Identity::new(
        "profile:response-outcome",
        "instance:response-outcome",
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn("turn:response-outcome");
    let dedup = DedupKey::from_identity(&identity, "submission:response-outcome");
    let receipt = match store
        .accept_submission(&dedup, &payload, "receipt:response-outcome", None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("a fresh store admits the submission"),
    };
    TurnRequest {
        identity,
        submission_id: "submission:response-outcome".to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: content.to_string(),
        verification: None,
        attachments: Vec::new(),
    }
}

fn control() -> TurnControl {
    TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(pet_loop::ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    }
}

/// What one run leaves behind, as far as the two statements under test are concerned.
struct Ran {
    accepted: Vec<String>,
    /// The `finishReason` of every recorded model message, in the order they were written.
    messages: Vec<String>,
    payloads: Vec<serde_json::Value>,
    report: pet_loop::TurnReport,
}

async fn run_scripted(label: &str, script: Vec<Step>) -> Ran {
    let fixture = Fixture::new(label);
    let store = open_store(&fixture.root);
    let source = Arc::new(ReadySource::default());
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).expect("limits"),
        script,
    ));
    let runner = fixture.runner(
        store.clone(),
        provider,
        Arc::clone(&source) as Arc<dyn ChildResultSource>,
    );
    let report = runner
        .run_turn(request_for(&store), control())
        .await
        .expect("the turn runs");
    let message_events: Vec<serde_json::Value> = store
        .read_all_events(SESSION, BRANCH)
        .expect("events read")
        .into_iter()
        .filter(|event| event.category == Category::ModelMessage)
        .map(|event| event.payload)
        .collect();
    let messages = message_events
        .iter()
        .map(|payload| {
            payload["finishReason"]
                .as_str()
                .unwrap_or_default()
                .to_string()
        })
        .collect();
    let accepted = source.accepted_refs();
    fixture.cleanup();
    Ran {
        accepted,
        messages,
        payloads: message_events,
        report,
    }
}

struct Case {
    label: String,
    finish: FinishReason,
    text: &'static str,
    tool_call: bool,
}

impl Case {
    fn outcome(&self) -> ProviderOutcome {
        ProviderOutcome {
            finish_reason: self.finish,
            usage: Usage::reported(10, 5),
            text: self.text.to_string(),
            reasoning: String::new(),
            tool_calls: if self.tool_call {
                vec![ToolCallDraft {
                    call_index: 0,
                    tool_name: "fs.read".to_string(),
                    arguments: serde_json::json!({ "path": "note.txt" }),
                }]
            } else {
                Vec::new()
            },
            attempts: 1,
        }
    }

    /// The wire spelling of the finish reason, taken from the type so the assertion cannot
    /// drift from the record.
    fn finish_word(&self) -> String {
        serde_json::to_value(self.finish)
            .expect("a finish reason serializes")
            .as_str()
            .expect("a finish reason is a string")
            .to_string()
    }

    async fn run(&self) -> Ran {
        run_scripted(&self.label, vec![Step::Outcome(self.outcome())]).await
    }
}

/// Stop / ToolUse / Length × empty or non-empty body × with or without a tool call.
fn served_cases() -> Vec<Case> {
    let mut cases = Vec::new();
    for finish in [
        FinishReason::Stop,
        FinishReason::ToolUse,
        FinishReason::Length,
    ] {
        for (body, text) in [("body", "a reply"), ("empty-body", "")] {
            for (calls, tool_call) in [("call", true), ("no-call", false)] {
                cases.push(Case {
                    label: format!(
                        "{}-{body}-{calls}",
                        serde_json::to_value(finish)
                            .expect("a finish reason serializes")
                            .as_str()
                            .expect("string")
                    ),
                    finish,
                    text,
                    tool_call,
                });
            }
        }
    }
    cases
}

/// Error / ContentFilter / Cancelled × empty or non-empty body × with or without a tool call.
fn failure_cases() -> Vec<Case> {
    let mut cases = Vec::new();
    for finish in [
        FinishReason::Error,
        FinishReason::ContentFilter,
        FinishReason::Cancelled,
    ] {
        for (body, text) in [("body", "a reply the endpoint refused"), ("empty-body", "")] {
            for (calls, tool_call) in [("call", true), ("no-call", false)] {
                cases.push(Case {
                    label: format!(
                        "{}-{body}-{calls}",
                        serde_json::to_value(finish)
                            .expect("a finish reason serializes")
                            .as_str()
                            .expect("string")
                    ),
                    finish,
                    text,
                    tool_call,
                });
            }
        }
    }
    cases
}

#[tokio::test(flavor = "multi_thread")]
async fn a_served_reply_records_the_message_and_confirms_the_inputs_it_carried() {
    for case in served_cases() {
        let ran = case.run().await;
        assert_eq!(
            ran.accepted,
            vec![RECEIPT.to_string()],
            "{}: a served reply read the input once ({:?})",
            case.label,
            ran.report.terminal_state
        );
        assert!(
            !ran.messages.is_empty(),
            "{}: a served reply is recorded",
            case.label
        );
        assert_eq!(
            ran.messages[0],
            case.finish_word(),
            "{}: the first record is this reply, with its own finish reason",
            case.label
        );
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_failure_finish_confirms_no_receipt_and_never_delivers_failure_body() {
    for case in failure_cases() {
        let ran = case.run().await;
        assert!(
            ran.accepted.is_empty(),
            "{}: the endpoint ended the request instead of answering it, so the input is still \
             pending ({})",
            case.label,
            ran.accepted.join(", ")
        );
        if case.text.is_empty() {
            assert!(
                ran.messages.is_empty(),
                "{}: empty failure output writes zero model messages: {:?}",
                case.label,
                ran.messages
            );
        } else {
            assert_eq!(
                ran.messages,
                vec![case.finish_word()],
                "{}: non-empty partial failure text is recorded once under its own non-complete finishReason",
                case.label
            );
            let payload = &ran.payloads[0];
            assert_ne!(payload["finishReason"], serde_json::json!("stop"));
            let blocks = payload["blocks"].as_array().expect("blocks array");
            assert!(
                blocks
                    .iter()
                    .all(|b| matches!(b["kind"].as_str(), Some("text" | "reasoning_text"))),
                "partial context record never carries tool calls: {payload}"
            );
            let recorded_text: String = blocks
                .iter()
                .filter(|b| b["kind"] == "text")
                .filter_map(|b| b["text"].as_str())
                .collect();
            assert_eq!(recorded_text, case.text);
        }
        assert!(
            ran.report.answer.trim().is_empty(),
            "{}: the failure text is not the turn's answer: {:?}",
            case.label,
            ran.report.answer
        );
        let expected = if case.finish == FinishReason::Cancelled {
            TerminalState::Cancelled
        } else {
            TerminalState::Failed
        };
        assert_eq!(
            ran.report.terminal_state, expected,
            "{}: the turn ends as the failure it was",
            case.label
        );
    }
}

/// A length cut is served: the text is the prefix the continuation builds on, so the inputs
/// it carried are confirmed — once — and the delivered answer is the joined body.
#[tokio::test(flavor = "multi_thread")]
async fn a_length_cut_confirms_its_inputs_and_delivers_the_joined_continuation() {
    let mut cut = text("partial");
    cut.finish_reason = FinishReason::Length;
    let ran = run_scripted(
        "length-continuation",
        vec![Step::Outcome(cut), Step::Outcome(text(" recovered"))],
    )
    .await;
    assert_eq!(
        ran.report.terminal_state,
        TerminalState::DeliveredUnverified,
        "the joined continuation is the turn's delivery"
    );
    assert_eq!(ran.report.answer, "partial recovered");
    assert_eq!(
        ran.accepted,
        vec![RECEIPT.to_string()],
        "the served cut read the input, and the confirmation is written once"
    );
    assert_eq!(ran.messages.first().map(String::as_str), Some("length"));
}

/// An empty stop is served but delivers no body: the inputs are confirmed (the model read
/// them) and nothing is handed over as the answer.
#[tokio::test(flavor = "multi_thread")]
async fn an_empty_stop_is_served_but_delivers_no_answer() {
    let ran = run_scripted(
        "empty-stop",
        vec![
            Step::Outcome(text("")),
            Step::Outcome(text("")),
            Step::Outcome(text("")),
        ],
    )
    .await;
    assert_eq!(
        ran.accepted,
        vec![RECEIPT.to_string()],
        "the endpoint served these requests, so the input was read"
    );
    assert!(
        ran.report.answer.trim().is_empty(),
        "{:?}",
        ran.report.answer
    );
    assert_eq!(ran.report.terminal_state, TerminalState::Failed);
}

/// A `ProviderError` is not an outcome at all: it is the other shape of "no reply", and it
/// has to stay exactly as unreceipted as a failure finish.
#[tokio::test(flavor = "multi_thread")]
async fn a_provider_error_confirms_no_receipt_and_records_no_message() {
    let ran = run_scripted(
        "provider-error",
        vec![Step::Error(ProviderError::new(
            ProviderErrorClass::Transport,
            "the connection closed before the body",
        ))],
    )
    .await;
    assert!(ran.accepted.is_empty(), "{:?}", ran.accepted);
    assert!(ran.messages.is_empty(), "{:?}", ran.messages);
    assert_eq!(ran.report.terminal_state, TerminalState::Failed);
}

// ---------------------------------------------------------------------------
// Bounded finalization outcomes: length continuation and budget wrap-up
// ---------------------------------------------------------------------------

/// The child result a continuation or wrap-up must carry and confirm. It is offered only
/// after the first response, with its own receipt, so a first-request `ReadySource` cannot
/// make the confirmation look real.
const LATE_RECEIPT: &str = "task:late@2";
const LATE_RESULT: &str = "CHILD-RESULT-LATE the subtask finished while the turn was running";

struct LateSource {
    asks: AtomicU64,
    accepted: Mutex<Vec<String>>,
}

impl LateSource {
    fn new() -> Arc<Self> {
        Arc::new(LateSource {
            asks: AtomicU64::new(0),
            accepted: Mutex::new(Vec::new()),
        })
    }

    fn accepted_refs(&self) -> Vec<String> {
        self.accepted.lock().expect("accepted").clone()
    }
}

impl ChildResultSource for LateSource {
    fn adopted_for_turn(&self, _scope: &ChildTurnScope) -> Option<ChildAdoption> {
        let ask = self.asks.fetch_add(1, Ordering::SeqCst);
        if ask == 0 {
            return None;
        }
        Some(ChildAdoption {
            text: LATE_RESULT.to_string(),
            refs: vec![LATE_RECEIPT.to_string()],
        })
    }

    fn accepted(&self, _scope: &ChildTurnScope, refs: &[String]) {
        self.accepted
            .lock()
            .expect("accepted")
            .extend(refs.iter().cloned());
    }
}

struct FinishCase {
    label: String,
    finish: FinishReason,
    text: &'static str,
    tool_call: bool,
}

impl FinishCase {
    fn outcome(&self) -> ProviderOutcome {
        ProviderOutcome {
            finish_reason: self.finish,
            usage: Usage::reported(10, 5),
            text: self.text.to_string(),
            reasoning: String::new(),
            tool_calls: if self.tool_call {
                vec![ToolCallDraft {
                    call_index: 0,
                    tool_name: "fs.read".to_string(),
                    arguments: serde_json::json!({ "path": "note.txt" }),
                }]
            } else {
                Vec::new()
            },
            attempts: 1,
        }
    }

    fn finish_word(&self) -> String {
        serde_json::to_value(self.finish)
            .expect("a finish reason serializes")
            .as_str()
            .expect("a finish reason is a string")
            .to_string()
    }

    fn served(&self) -> bool {
        matches!(self.finish, FinishReason::Stop | FinishReason::Length)
    }
}

fn finalization_cases(prefix: &str) -> Vec<FinishCase> {
    let mut cases = Vec::new();
    for finish in [
        FinishReason::Stop,
        FinishReason::Length,
        FinishReason::Error,
        FinishReason::ContentFilter,
        FinishReason::Cancelled,
    ] {
        let word = serde_json::to_value(finish)
            .expect("a finish reason serializes")
            .as_str()
            .expect("string")
            .to_string();
        for (body, text) in [("body", "a reply"), ("empty-body", "")] {
            for (calls, tool_call) in [("call", true), ("no-call", false)] {
                cases.push(FinishCase {
                    label: format!("{prefix}-{word}-{body}-{calls}"),
                    finish,
                    text,
                    tool_call,
                });
            }
        }
    }
    cases
}

struct FinalizationRan {
    accepted: Vec<String>,
    messages: Vec<String>,
    events: Vec<pet_kernel::event::EventEnvelope>,
    report: pet_loop::TurnReport,
    requests: Vec<ProviderRequest>,
    delivery_body: Option<String>,
    finalization: Vec<serde_json::Value>,
}

fn joined(request: &ProviderRequest) -> String {
    request
        .messages
        .iter()
        .map(|message| message.text.as_str())
        .collect::<Vec<_>>()
        .join("\n")
}

fn collect_finalization_ran(
    store: &Store,
    report: pet_loop::TurnReport,
    accepted: Vec<String>,
    requests: Vec<ProviderRequest>,
) -> FinalizationRan {
    let raw_events = store.read_all_events(SESSION, BRANCH).expect("events read");
    let messages = raw_events
        .iter()
        .filter(|event| event.category == Category::ModelMessage)
        .map(|event| {
            event.payload["finishReason"]
                .as_str()
                .unwrap_or_default()
                .to_string()
        })
        .collect();
    let events = raw_events.clone();
    let delivery_body = raw_events
        .iter()
        .find(|event| event.category == Category::Delivery)
        .map(|event| {
            let digest = event.payload["contentRef"]["digest"]
                .as_str()
                .expect("delivery digest");
            let bytes = store.get_blob(digest).expect("delivery blob");
            String::from_utf8(bytes).expect("delivery text")
        });
    let finalization = report
        .finalization_records
        .iter()
        .map(|reference| {
            let bytes = store
                .get_blob(&reference.digest)
                .expect("finalization blob");
            serde_json::from_slice(&bytes).expect("finalization JSON")
        })
        .collect();
    FinalizationRan {
        accepted,
        messages,
        events,
        report,
        requests,
        delivery_body,
        finalization,
    }
}

/// The consumed receipt and the served reply that consumed it are one Store transaction and
/// one publish batch, with the model message first.
fn assert_consumption_batch(
    events: &[pet_kernel::event::EventEnvelope],
    receipt: &str,
    served: bool,
) {
    let consumed: Vec<&pet_kernel::event::EventEnvelope> = events
        .iter()
        .filter(|event| {
            event.category == Category::Branch
                && event.payload["kind"] == serde_json::json!("async_consumed")
                && event.payload["receipt"] == serde_json::json!(receipt)
        })
        .collect();
    if !served {
        assert!(
            consumed.is_empty(),
            "an unserved reply must not write consumption for {receipt}: {consumed:?}"
        );
        return;
    }
    assert_eq!(
        consumed.len(),
        1,
        "a served reply consumes {receipt} exactly once: {consumed:?}"
    );
    let request_id = consumed[0].payload["requestId"].clone();
    let message = events
        .iter()
        .find(|event| {
            event.category == Category::ModelMessage && event.payload["requestId"] == request_id
        })
        .expect("the served reply that consumed the receipt wrote its model message");
    assert_ne!(
        consumed[0].event_id, message.event_id,
        "reply and consumption are distinct events"
    );
    assert_eq!(
        consumed[0].watermark.durable_commit.transaction_id,
        message.watermark.durable_commit.transaction_id,
        "reply and consumption commit in one Store transaction"
    );
    assert_eq!(
        consumed[0].sequence,
        message.sequence + 1,
        "consumption follows the reply in the same batch: message {:?}, consumption {:?}",
        message.sequence,
        consumed[0].sequence
    );
    assert!(
        message.watermark.published_at.is_some() && consumed[0].watermark.published_at.is_some(),
        "the whole batch is published together"
    );
    assert_eq!(consumed[0].identity.session_id, SESSION);
    assert_eq!(consumed[0].identity.branch_id, BRANCH);
    assert_eq!(
        consumed[0].identity.turn_id.as_deref(),
        Some("turn:response-outcome")
    );
}

fn read_tool_use() -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(10, 5),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![ToolCallDraft {
            call_index: 0,
            tool_name: "fs.read".to_string(),
            arguments: serde_json::json!({ "path": "note.txt" }),
        }],
        attempts: 1,
    }
}

async fn run_length_finalization(case: &FinishCase) -> FinalizationRan {
    let fixture = Fixture::new(&format!("length-{}", case.label));
    let store = open_store(&fixture.root);
    let source = LateSource::new();
    let mut cut = text("partial");
    cut.finish_reason = FinishReason::Length;
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).expect("limits"),
        vec![Step::Outcome(cut), Step::Outcome(case.outcome())],
    ));
    let runner = fixture.runner(
        store.clone(),
        Arc::clone(&provider),
        Arc::clone(&source) as Arc<dyn ChildResultSource>,
    );
    let report = runner
        .run_turn(request_for(&store), control())
        .await
        .expect("the turn runs");
    let ran = collect_finalization_ran(&store, report, source.accepted_refs(), provider.requests());
    fixture.cleanup();
    ran
}

async fn run_wrap_up_finalization(case: &FinishCase) -> FinalizationRan {
    let fixture = Fixture::new(&format!("wrapup-{}", case.label));
    let store = open_store(&fixture.root);
    let source = LateSource::new();
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).expect("limits"),
        vec![
            Step::Outcome(read_tool_use()),
            Step::Outcome(case.outcome()),
        ],
    ));
    let runner = fixture.runner_with_limit(
        store.clone(),
        Arc::clone(&provider),
        Arc::clone(&source) as Arc<dyn ChildResultSource>,
        Some(1),
    );
    let report = runner
        .run_turn(request_for(&store), control())
        .await
        .expect("the turn runs");
    let ran = collect_finalization_ran(&store, report, source.accepted_refs(), provider.requests());
    fixture.cleanup();
    ran
}

/// A length continuation is a served request, so its outcome decides both durable
/// statements: `Stop`/`Length` confirm the child result the continuation really carried and
/// record the reply; `Error`/`ContentFilter`/`Cancelled` do neither, and their text never
/// replaces the draft the turn already had. Only a usable `Stop` recovers the answer.
#[tokio::test(flavor = "multi_thread")]
async fn length_continuation_confirmations_and_delivery_follow_its_own_finish_reason() {
    for case in finalization_cases("length") {
        let ran = run_length_finalization(&case).await;
        assert!(
            ran.requests.len() >= 2,
            "{}: cut round and continuation: {:?}",
            case.label,
            ran.requests.len()
        );
        assert!(
            !joined(&ran.requests[0]).contains(LATE_RESULT),
            "{}: the first request must not already carry the late child result",
            case.label
        );
        assert!(
            joined(&ran.requests[1]).contains(LATE_RESULT),
            "{}: the continuation carries the late child result",
            case.label
        );
        assert_eq!(
            ran.messages.first().map(String::as_str),
            Some("length"),
            "{}: the served cut wrote its message",
            case.label
        );
        assert_eq!(
            ran.finalization[0]["finalization"]["outcome"],
            if case.finish == FinishReason::Length {
                serde_json::json!("still_length")
            } else if case.finish == FinishReason::Stop && !case.tool_call && !case.text.is_empty()
            {
                serde_json::json!("recovered_text")
            } else {
                serde_json::json!("failed_other")
            },
            "{}: the continuation outcome names this attempt's own reply",
            case.label
        );
        if case.served() {
            assert_eq!(
                ran.accepted,
                vec![LATE_RECEIPT.to_string()],
                "{}: a served continuation confirmed the late child result once",
                case.label
            );
            assert_eq!(
                ran.messages.get(1).map(String::as_str),
                Some(case.finish_word().as_str()),
                "{}: the served continuation recorded its own finish reason",
                case.label
            );
        } else {
            assert!(
                ran.accepted.is_empty(),
                "{}: a failure finish confirmed no receipt ({})",
                case.label,
                ran.accepted.join(", ")
            );
            assert_eq!(
                ran.messages,
                vec!["length".to_string()],
                "{}: a failure finish recorded no model message",
                case.label
            );
            assert_eq!(
                ran.report.terminal_state,
                TerminalState::Failed,
                "{}: the turn failed rather than delivering a failure reply",
                case.label
            );
            assert!(
                !ran.report.answer.contains("a reply"),
                "{}: failure text is not delivered: {:?}",
                case.label,
                ran.report.answer
            );
            assert_eq!(
                ran.delivery_body.as_deref(),
                Some("partial"),
                "{}: only the draft that existed before the failure is delivered",
                case.label
            );
            assert!(
                ran.report
                    .reason_codes
                    .iter()
                    .any(|code| code.code == "length_limit_exhausted"),
                "{}: the reason names the length exhaustion",
                case.label
            );
        }
        assert_consumption_batch(&ran.events, LATE_RECEIPT, case.served());
        match case.finish {
            FinishReason::Stop if !case.tool_call && !case.text.is_empty() => {
                assert_eq!(
                    ran.report.terminal_state,
                    TerminalState::DeliveredUnverified,
                    "{}: a usable Stop recovers the answer",
                    case.label
                );
                assert_eq!(ran.report.answer, format!("partial{}", case.text));
            }
            FinishReason::Stop => {
                assert_eq!(
                    ran.report.terminal_state,
                    TerminalState::Failed,
                    "{}: an empty or tool-calling Stop is not a recovered answer",
                    case.label
                );
                assert_eq!(ran.report.answer, "partial");
                assert_eq!(ran.delivery_body.as_deref(), Some("partial"));
            }
            FinishReason::Length => {
                assert_eq!(
                    ran.report.terminal_state,
                    TerminalState::DeliveredUnverified,
                    "{}: a Length continuation stays served and the bounded continuation settles it",
                    case.label
                );
                assert!(ran
                    .report
                    .answer
                    .contains("settled after the scripted reply"));
            }
            FinishReason::Error
            | FinishReason::ContentFilter
            | FinishReason::Cancelled
            | FinishReason::ToolUse => {}
        }
    }
}

/// Symmetric matrix for the budget wrap-up: it confirms receipts and records the message
/// of a served reply (`Stop`/`Length`), never of a failure finish; only a usable `Stop`
/// becomes the delivered answer, so truncated/failed text is never reported as recovered.
#[tokio::test(flavor = "multi_thread")]
async fn budget_wrap_up_confirmations_and_delivery_follow_its_own_finish_reason() {
    for case in finalization_cases("wrapup") {
        let ran = run_wrap_up_finalization(&case).await;
        assert!(
            ran.requests.len() >= 2,
            "{}: work request and wrap-up: {:?}",
            case.label,
            ran.requests.len()
        );
        assert!(
            !joined(&ran.requests[0]).contains(LATE_RESULT),
            "{}: the first request must not already carry the late child result",
            case.label
        );
        assert!(
            joined(&ran.requests[1]).contains(LATE_RESULT),
            "{}: the wrap-up carries the late child result",
            case.label
        );
        assert_eq!(
            ran.report.terminal_state,
            TerminalState::BudgetExhausted,
            "{}: the budget terminal still stands",
            case.label
        );
        assert_eq!(
            ran.finalization[0]["finalization"]["trigger"],
            serde_json::json!("budget_wrapup"),
            "{}: the attempt is the budget wrap-up",
            case.label
        );
        assert_eq!(
            ran.finalization[0]["finalization"]["attemptIndex"],
            serde_json::json!(0),
            "{}: the wrap-up keeps attempt index 0",
            case.label
        );
        assert_eq!(
            ran.finalization[0]["finalization"]["observed"]["finishReason"],
            serde_json::json!(case.finish_word()),
            "{}: the observed finish reason is the reply's own",
            case.label
        );
        if case.served() {
            assert_eq!(
                ran.accepted,
                vec![LATE_RECEIPT.to_string()],
                "{}: a served wrap-up confirmed the late child result once",
                case.label
            );
            assert_eq!(
                ran.messages,
                vec!["tool_use".to_string(), case.finish_word()],
                "{}: a served wrap-up recorded its own finish reason",
                case.label
            );
        } else {
            assert!(
                ran.accepted.is_empty(),
                "{}: a failure finish confirms no receipt ({})",
                case.label,
                ran.accepted.join(", ")
            );
            assert_eq!(
                ran.messages,
                vec!["tool_use".to_string()],
                "{}: a failure finish recorded no model message",
                case.label
            );
        }
        assert_consumption_batch(&ran.events, LATE_RECEIPT, case.served());
        let complete =
            case.finish == FinishReason::Stop && !case.tool_call && !case.text.is_empty();
        if complete {
            assert_eq!(ran.report.answer, case.text);
            assert_eq!(ran.delivery_body.as_deref(), Some(case.text));
            assert_eq!(
                ran.finalization[0]["finalization"]["outcome"],
                serde_json::json!("recovered_text"),
                "{}: only a usable Stop is recovered text",
                case.label
            );
        } else {
            assert!(
                ran.report.answer.trim().is_empty(),
                "{}: truncated/failed/unusable text is not the turn's answer: {:?}",
                case.label,
                ran.report.answer
            );
            assert!(
                !ran.delivery_body
                    .as_deref()
                    .unwrap_or_default()
                    .contains("a reply"),
                "{}: the delivery must not carry truncated/failed text: {:?}",
                case.label,
                ran.delivery_body
            );
            assert_eq!(
                ran.finalization[0]["finalization"]["outcome"],
                serde_json::json!("failed_other"),
                "{}: only a usable Stop may be marked recovered_text",
                case.label
            );
        }
    }
}

/// A normal round that ends on a receipt which only appeared **after** the first request:
/// the second request carries it, and the served reply writes its model message and the
/// consumption fact in one batch, reply first.
#[tokio::test(flavor = "multi_thread")]
async fn a_normal_round_consumes_a_late_receipt_in_the_same_batch_as_its_reply() {
    let fixture = Fixture::new("normal-late-receipt");
    let store = open_store(&fixture.root);
    let source = LateSource::new();
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).expect("limits"),
        vec![
            Step::Outcome(read_tool_use()),
            Step::Outcome(text("final answer after the late receipt")),
        ],
    ));
    let runner = fixture.runner(
        store.clone(),
        Arc::clone(&provider),
        Arc::clone(&source) as Arc<dyn ChildResultSource>,
    );
    let report = runner
        .run_turn(request_for(&store), control())
        .await
        .expect("the turn runs");
    assert_eq!(report.answer, "final answer after the late receipt");
    let requests = provider.requests();
    assert_eq!(
        requests.len(),
        2,
        "tool round then final round: {requests:?}"
    );
    assert!(
        !joined(&requests[0]).contains(LATE_RESULT),
        "the first request must not already carry the late receipt"
    );
    assert!(
        joined(&requests[1]).contains(LATE_RESULT),
        "the later round carries the late receipt: {}",
        joined(&requests[1])
    );
    let events = store.read_all_events(SESSION, BRANCH).expect("events read");
    let messages: Vec<&str> = events
        .iter()
        .filter(|event| event.category == Category::ModelMessage)
        .map(|event| event.payload["finishReason"].as_str().unwrap_or_default())
        .collect();
    assert_eq!(messages, vec!["tool_use", "stop"]);
    assert_consumption_batch(&events, LATE_RECEIPT, true);
    assert_eq!(source.accepted_refs(), vec![LATE_RECEIPT.to_string()]);
    fixture.cleanup();
}
