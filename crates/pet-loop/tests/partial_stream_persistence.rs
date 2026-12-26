use std::collections::VecDeque;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use pet_kernel::event::{Category, EventEnvelope, TerminalState};
use pet_kernel::ports::{
    BoxFut, ChatMessage, FinishReason, ModelLimits, PermissionMode, Provider, ProviderError,
    ProviderErrorClass, ProviderErrorStage, ProviderOutcome, ProviderRequest, ProviderSink, Role,
    ToolCallDraft, Usage,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, DisplaySink, DisplayStream, DisplayUpdate, LoopConfig, ProcessVerifier,
    ScriptedBroker, SharedSteering, TurnControl, TurnReport, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};
use serde_json::{json, Value};

const PROFILE: &str = "profile:partial-stream";
const INSTANCE: &str = "instance:partial-stream";
const SESSION: &str = "session:partial-stream";
const BRANCH: &str = "branch:main";

fn temp_root(label: &str) -> PathBuf {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-loop-partial-stream-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("workspace dir");
    root
}

#[derive(Default)]
struct RecordingDisplay {
    assistant_text_frames: Mutex<Vec<String>>,
    reasoning_frames: Mutex<Vec<String>>,
    durable_events: Mutex<Vec<String>>,
    near_limit_cancel: Mutex<Option<CancelToken>>,
}

impl DisplaySink for RecordingDisplay {
    fn display(&self, update: DisplayUpdate<'_>) {
        match update.stream {
            DisplayStream::AssistantText => self
                .assistant_text_frames
                .lock()
                .expect("frames")
                .push(update.full_text.to_string()),
            DisplayStream::AssistantReasoning => self
                .reasoning_frames
                .lock()
                .expect("reasoning frames")
                .push(update.full_text.to_string()),
            _ => {}
        }
    }

    fn diagnostic(&self, _identity: &Identity, _kind: &str, note: &str) {
        if note.contains("work request(s) remain") {
            if let Some(cancel) = self.near_limit_cancel.lock().expect("cancel slot").take() {
                cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
            }
        }
    }

    fn durable(&self, event: &EventEnvelope) {
        self.durable_events
            .lock()
            .expect("durable")
            .push(format!("{:?}", event.category));
    }
}

enum Step {
    CancelAfterPartial {
        text: String,
        reasoning: String,
        emit_unconfirmed_tool: bool,
    },
    CancelReasoningOnly {
        reasoning: String,
    },
    OverflowAfterPartial {
        text: String,
        reasoning: String,
    },
    MalformedAfterPartial {
        text: String,
        reasoning: String,
    },
    TransportErrorAfterPartial {
        text: String,
        reasoning: String,
    },
    Outcome(ProviderOutcome),
}

type SharedRequests = Arc<Mutex<Vec<Vec<ChatMessage>>>>;

struct ScriptedPartialProvider {
    steps: Mutex<VecDeque<Step>>,
    requests: SharedRequests,
    request_ids: Mutex<Vec<String>>,
    external_cancel: Option<CancelToken>,
}

impl ScriptedPartialProvider {
    fn new(steps: Vec<Step>, external_cancel: Option<CancelToken>) -> (Arc<Self>, SharedRequests) {
        let requests = Arc::new(Mutex::new(Vec::new()));
        let provider = Arc::new(Self {
            steps: Mutex::new(steps.into()),
            requests: requests.clone(),
            request_ids: Mutex::new(Vec::new()),
            external_cancel,
        });
        (provider, requests)
    }
}

fn text_outcome(text: &str) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::Stop,
        usage: Usage::reported(12, 4),
        text: text.to_string(),
        reasoning: String::new(),
        tool_calls: Vec::new(),
        attempts: 1,
    }
}

impl Provider for ScriptedPartialProvider {
    fn provider_id(&self) -> &str {
        "provider:partial-stream"
    }

    fn default_model_id(&self) -> &str {
        "model:partial-stream"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(ModelLimits::declared(131_072, 8_192).expect("limits"))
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
            .push(request.messages.clone());
        self.request_ids
            .lock()
            .expect("request ids")
            .push(request.request_id.clone());
        let mut queue = self.steps.lock().expect("steps");
        let step = if queue.is_empty() {
            Step::Outcome(text_outcome("default follow-up answer"))
        } else {
            queue.pop_front().expect("queue non-empty")
        };
        drop(queue);
        Box::pin(async move {
            match step {
                Step::CancelAfterPartial {
                    text,
                    reasoning,
                    emit_unconfirmed_tool,
                } => {
                    if !reasoning.is_empty() {
                        sink.on_reasoning(&reasoning);
                    }
                    if !text.is_empty() {
                        sink.on_text(&text);
                    }
                    if emit_unconfirmed_tool {
                        sink.on_tool_call(ToolCallDraft {
                            call_index: 0,
                            tool_name: "fs.write".to_string(),
                            arguments: json!({"path": "partial-never.txt", "content": "unconfirmed"}),
                        });
                    }
                    if let Some(cancel) = &self.external_cancel {
                        cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
                    }
                    Err(ProviderError::cancelled())
                }
                Step::CancelReasoningOnly { reasoning } => {
                    sink.on_reasoning(&reasoning);
                    if let Some(cancel) = &self.external_cancel {
                        cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
                    }
                    Err(ProviderError::cancelled())
                }
                Step::OverflowAfterPartial { text, reasoning } => {
                    if !reasoning.is_empty() {
                        sink.on_reasoning(&reasoning);
                    }
                    sink.on_text(&text);
                    Err(ProviderError::new(
                        ProviderErrorClass::RequestRejected,
                        "provider returned HTTP 400: {\"error\":{\"code\":\"context_length_exceeded\"}}",
                    )
                    .with_stage(ProviderErrorStage::Stream))
                }
                Step::MalformedAfterPartial { text, reasoning } => {
                    if !reasoning.is_empty() {
                        sink.on_reasoning(&reasoning);
                    }
                    sink.on_text(&text);
                    Err(ProviderError::new(
                        ProviderErrorClass::MalformedToolCall,
                        "tool arguments were not valid JSON",
                    )
                    .with_stage(ProviderErrorStage::Stream))
                }
                Step::TransportErrorAfterPartial { text, reasoning } => {
                    if !reasoning.is_empty() {
                        sink.on_reasoning(&reasoning);
                    }
                    if !text.is_empty() {
                        sink.on_text(&text);
                    }
                    Err(ProviderError::new(
                        ProviderErrorClass::Transport,
                        "synthetic mid-stream socket reset after visible output",
                    )
                    .with_stage(ProviderErrorStage::Stream))
                }
                Step::Outcome(outcome) => {
                    if !outcome.reasoning.is_empty() {
                        sink.on_reasoning(&outcome.reasoning);
                    }
                    if !outcome.text.is_empty() {
                        sink.on_text(&outcome.text);
                    }
                    for call in &outcome.tool_calls {
                        sink.on_tool_call(call.clone());
                    }
                    sink.on_usage(outcome.usage.clone());
                    Ok(outcome)
                }
            }
        })
    }
}

struct Env {
    root: PathBuf,
    store: Store,
    policy: PolicyConfig,
}

impl Env {
    fn new(label: &str) -> Self {
        let root = temp_root(label);
        std::fs::write(root.join("note.txt"), b"seed content\n").expect("seed file");
        let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1))
            .expect("store opens");
        let policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&root), 1)
            .journal_root(&pet_kernel::paths::display_path(&root.join("store")));
        Self {
            root,
            store,
            policy,
        }
    }

    fn runner(
        &self,
        provider: Arc<dyn Provider>,
        cancel: CancelToken,
    ) -> (TurnRunner, Arc<RecordingDisplay>, CancelToken) {
        self.runner_with_request_limit(provider, cancel, None)
    }

    fn runner_with_request_limit(
        &self,
        provider: Arc<dyn Provider>,
        cancel: CancelToken,
        request_limit: Option<u64>,
    ) -> (TurnRunner, Arc<RecordingDisplay>, CancelToken) {
        let display = Arc::new(RecordingDisplay::default());
        let mut config = LoopConfig {
            provider_id: "provider:partial-stream".to_string(),
            model_id: "model:partial-stream".to_string(),
            environment_tail: false,
            fish_school_enabled: false,
            turn_checkpoints: false,
            ..LoopConfig::default()
        };
        config.budget.max_model_requests = request_limit;
        config.mode = PermissionMode::Interactive;
        let runner = TurnRunner::new(
            self.store.clone(),
            provider,
            pet_tools::registry(&self.root),
            self.policy.clone(),
            Arc::new(ProcessVerifier::new()),
            config,
        );
        (runner, display, cancel)
    }

    async fn run(
        &self,
        runner: &TurnRunner,
        display: Arc<RecordingDisplay>,
        cancel: CancelToken,
        turn_slug: &str,
        text: &str,
    ) -> TurnReport {
        let identity = Identity::new(
            PROFILE,
            INSTANCE,
            1,
            "backend:local-harness",
            SESSION,
            BRANCH,
        )
        .with_turn(&format!("turn:{turn_slug}"));
        let payload = json!({"text": text});
        let submission_id = format!("submission:{turn_slug}");
        let dedup = DedupKey::from_identity(&identity, &submission_id);
        let receipt = match self
            .store
            .accept_submission(&dedup, &payload, &format!("receipt:{turn_slug}"), None)
            .expect("accept submission")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("fresh submission"),
        };
        let request = TurnRequest {
            identity,
            submission_id,
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: text.to_string(),
            verification: None,
            attachments: Vec::new(),
        };
        let control = TurnControl {
            cancel,
            display,
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: Arc::new(SharedSteering::new()),
        };
        runner
            .run_turn(request, control)
            .await
            .expect("turn settles")
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.store
            .read_all_events(SESSION, BRANCH)
            .expect("read branch events")
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

fn partial_model_messages(env: &Env) -> Vec<Value> {
    env.events()
        .into_iter()
        .filter(|event| event.category == Category::ModelMessage)
        .map(|event| event.payload)
        .collect()
}

fn count_assistant_containing(messages: &[ChatMessage], needle: &str) -> usize {
    messages
        .iter()
        .filter(|message| message.role == Role::Assistant && message.text.contains(needle))
        .count()
}

#[tokio::test(flavor = "multi_thread")]
async fn cancel_with_partial_text_and_reasoning_persists_once_without_side_effects() {
    let env = Env::new("cancel-partial");
    let partial_text = "partial answer body that the user already read on screen";
    let partial_reasoning = "private reasoning fragment before the stop";
    let user_cancel = CancelToken::new();
    let (provider, requests1) = ScriptedPartialProvider::new(
        vec![Step::CancelAfterPartial {
            text: partial_text.to_string(),
            reasoning: partial_reasoning.to_string(),
            emit_unconfirmed_tool: true,
        }],
        Some(user_cancel.clone()),
    );
    let (runner, display, cancel) = env.runner(provider, user_cancel);
    let report = env
        .run(
            &runner,
            display.clone(),
            cancel,
            "cancel-p1",
            "stream then cancel",
        )
        .await;

    assert_eq!(report.terminal_state, TerminalState::Cancelled);
    assert!(
        report.answer.is_empty(),
        "cancelled turn delivers no answer: {:?}",
        report.answer
    );
    assert_eq!(
        requests1.lock().expect("turn 1 provider requests").len(),
        1,
        "provider stream was called exactly once; partial persistence never re-asks the model"
    );
    assert_eq!(
        report.request_usage.len() as u64,
        report.model_calls,
        "no phantom usage booking row was added for partial persistence"
    );

    let events = env.events();
    assert!(
        !events.iter().any(|e| e.category == Category::Delivery),
        "cancelled turn produces no Delivery event"
    );
    assert!(
        !events.iter().any(|e| e.category == Category::ToolCall),
        "unconfirmed tool call from a cancelled stream never writes a tool_call"
    );
    assert!(
        !events.iter().any(|e| e.category == Category::Branch
            && e.payload.get("kind").and_then(Value::as_str) == Some("async_consumed")),
        "no async input receipt may be confirmed by partial persistence"
    );
    let cancel_resolution = events
        .iter()
        .find(|e| e.category == Category::CancelResolution)
        .expect("cancel resolution recorded");
    assert_eq!(cancel_resolution.payload["modelCallsAfterCancel"], json!(0));
    assert_eq!(
        cancel_resolution.payload["logicalResultSettled"],
        json!(true)
    );
    let terminal = events
        .iter()
        .find(|e| e.category == Category::TurnTerminal)
        .expect("turn terminal");
    assert_eq!(terminal.payload["terminalState"], json!("cancelled"));
    assert_eq!(
        terminal.payload["quiescence"]["sideEffectUnknown"],
        json!(false),
        "quiescence side-effect facts unchanged"
    );

    let partials = partial_model_messages(&env);
    assert_eq!(
        partials.len(),
        1,
        "exactly one partial model_message persisted: {partials:?}"
    );
    let partial = &partials[0];
    assert_eq!(partial["finishReason"], json!("cancelled"));
    assert_ne!(partial["finishReason"], json!("stop"));
    let partial_request_id = partial["requestId"]
        .as_str()
        .expect("requestId")
        .to_string();
    assert!(!partial_request_id.is_empty());
    assert!(
        partial["usage"].is_null(),
        "partial record invents no usage block"
    );
    let blocks = partial["blocks"].as_array().expect("blocks");
    assert!(blocks
        .iter()
        .all(|b| { matches!(b["kind"].as_str(), Some("text" | "reasoning_text")) }));
    let text_in_blocks: String = blocks
        .iter()
        .filter(|b| b["kind"] == "text")
        .filter_map(|b| b["text"].as_str())
        .collect();
    assert_eq!(text_in_blocks, partial_text);

    {
        let frames = display.assistant_text_frames.lock().expect("frames");
        assert_eq!(
            frames.len(),
            1,
            "partial persistence must not emit display deltas again: {frames:?}"
        );
        assert_eq!(frames[0], partial_text);
    }

    let (provider2, requests2) = ScriptedPartialProvider::new(
        vec![Step::Outcome(text_outcome("second turn normal answer"))],
        None,
    );
    let (runner2, display2, cancel2) = env.runner(provider2, CancelToken::new());
    env.run(&runner2, display2, cancel2, "cancel-p2", "continue please")
        .await;
    let req2_messages = requests2.lock().expect("req2")[0].clone();
    assert_eq!(
        count_assistant_containing(&req2_messages, partial_text),
        1,
        "partial assistant text must appear exactly once in next turn's model context"
    );
    let partial_assistant = req2_messages
        .iter()
        .find(|m| m.role == Role::Assistant && m.text.contains(partial_text))
        .expect("partial assistant message");
    assert!(partial_assistant.tool_calls.is_empty());
    assert!(partial_assistant.reasoning.contains(partial_reasoning));
    assert!(
        partial_assistant.text.contains("partial assistant output")
            || partial_assistant.text.contains("interrupted"),
        "model-visible partial message carries an explicit interruption marker: {partial_assistant:?}"
    );

    // Cold new TurnRunner over the same store (no shared in-memory session state).
    let (provider3, requests3) = ScriptedPartialProvider::new(
        vec![Step::Outcome(text_outcome("third cold turn answer"))],
        None,
    );
    let (runner3, display3, cancel3) = env.runner(provider3, CancelToken::new());
    env.run(&runner3, display3, cancel3, "cancel-p3", "cold check")
        .await;
    let req3_messages = requests3.lock().expect("req3")[0].clone();
    assert_eq!(count_assistant_containing(&req3_messages, partial_text), 1);
    assert_eq!(
        env.events()
            .iter()
            .filter(|e| e.category == Category::ModelMessage
                && e.payload["requestId"] == partial_request_id)
            .count(),
        1,
        "replay/cold store log holds exactly one ModelMessage for that requestId"
    );
    env.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn transport_stream_error_after_text_keeps_failed_reason_and_reaches_next_turn() {
    let env = Env::new("transport-partial");
    let partial_text = "half a sentence streamed before the transport died";
    let (provider, _) = ScriptedPartialProvider::new(
        vec![Step::TransportErrorAfterPartial {
            text: partial_text.to_string(),
            reasoning: "broken thought".to_string(),
        }],
        None,
    );
    let (runner, display, cancel) = env.runner(provider, CancelToken::new());
    let report = env
        .run(
            &runner,
            display,
            cancel,
            "transport-p1",
            "read a lot and stream",
        )
        .await;

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert!(
        report
            .reason_codes
            .iter()
            .any(|code| code.code == "provider_error"),
        "original transport failure reason preserved: {:?}",
        report.reason_codes
    );
    assert!(
        !report.answer.contains(partial_text),
        "partial stream is not delivered as final answer"
    );
    assert!(!env
        .events()
        .iter()
        .any(|e| e.category == Category::Delivery));
    let partials = partial_model_messages(&env);
    assert_eq!(partials.len(), 1);
    assert_eq!(partials[0]["finishReason"], json!("error"));
    if let Some(last_row) = report.request_usage.last() {
        assert_eq!(partials[0]["requestId"], json!(last_row.request_id));
    }

    let (provider2, requests2) = ScriptedPartialProvider::new(
        vec![Step::Outcome(text_outcome("recovered in next turn"))],
        None,
    );
    let (runner2, display2, cancel2) = env.runner(provider2, CancelToken::new());
    env.run(&runner2, display2, cancel2, "transport-p2", "carry on")
        .await;
    let messages = requests2.lock().expect("req2")[0].clone();
    assert_eq!(count_assistant_containing(&messages, partial_text), 1);
    env.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn content_filter_partial_outcome_persists_with_its_marker_and_no_tool_calls() {
    let env = Env::new("content-filter-partial");
    let outcome = ProviderOutcome {
        finish_reason: FinishReason::ContentFilter,
        usage: Usage::reported(12, 5),
        text: "partial text before content filter".to_string(),
        reasoning: String::new(),
        tool_calls: vec![ToolCallDraft {
            call_index: 0,
            tool_name: "fs.write".to_string(),
            arguments: json!({"path": "filtered-never.txt"}),
        }],
        attempts: 1,
    };
    let (provider, _) = ScriptedPartialProvider::new(vec![Step::Outcome(outcome)], None);
    let (runner, display, cancel) = env.runner(provider, CancelToken::new());
    let report = env
        .run(
            &runner,
            display,
            cancel,
            "filter-p1",
            "produce filtered text",
        )
        .await;

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(
        report
            .reason_codes
            .iter()
            .map(|c| c.code.as_str())
            .collect::<Vec<_>>(),
        vec!["provider_error"],
        "ContentFilter failure reason stays provider_error: {:?}",
        report.reason_codes
    );
    assert!(report.answer.is_empty());
    assert!(!env
        .events()
        .iter()
        .any(|e| e.category == Category::Delivery));
    assert!(!env
        .events()
        .iter()
        .any(|e| e.category == Category::ToolCall));
    let partials = partial_model_messages(&env);
    assert_eq!(partials.len(), 1);
    assert_eq!(partials[0]["finishReason"], json!("content_filter"));

    let (provider2, requests2) =
        ScriptedPartialProvider::new(vec![Step::Outcome(text_outcome("after filter turn"))], None);
    let (runner2, display2, cancel2) = env.runner(provider2, CancelToken::new());
    env.run(&runner2, display2, cancel2, "filter-p2", "try again")
        .await;
    let messages = requests2.lock().expect("req2")[0].clone();
    assert_eq!(
        count_assistant_containing(&messages, "partial text before content filter"),
        1
    );
    env.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn empty_partial_output_writes_zero_model_messages() {
    // 1) Cancel before any chunk.
    let env1 = Env::new("empty-cancel");
    let cancel1 = CancelToken::new();
    let (provider1, _) = ScriptedPartialProvider::new(
        vec![Step::CancelAfterPartial {
            text: String::new(),
            reasoning: String::new(),
            emit_unconfirmed_tool: true,
        }],
        Some(cancel1.clone()),
    );
    let (runner1, display1, control_cancel1) = env1.runner(provider1, cancel1);
    let report1 = env1
        .run(
            &runner1,
            display1,
            control_cancel1,
            "empty-c1",
            "cancel immediately",
        )
        .await;
    assert_eq!(report1.terminal_state, TerminalState::Cancelled);
    assert!(partial_model_messages(&env1).is_empty());
    env1.cleanup();

    // 2) Transport error before any chunk.
    let env2 = Env::new("empty-error");
    let (provider2, _) = ScriptedPartialProvider::new(
        vec![Step::TransportErrorAfterPartial {
            text: String::new(),
            reasoning: String::new(),
        }],
        None,
    );
    let (runner2, display2, cancel2) = env2.runner(provider2, CancelToken::new());
    let report2 = env2
        .run(&runner2, display2, cancel2, "empty-e1", "fail immediately")
        .await;
    assert_eq!(report2.terminal_state, TerminalState::Failed);
    assert!(partial_model_messages(&env2).is_empty());
    env2.cleanup();

    // 3) ContentFilter with empty text/reasoning but an unconfirmed tool call.
    let env3 = Env::new("empty-filter");
    let outcome3 = ProviderOutcome {
        finish_reason: FinishReason::ContentFilter,
        usage: Usage::reported(12, 1),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![ToolCallDraft {
            call_index: 0,
            tool_name: "fs.read".to_string(),
            arguments: json!({"path": "note.txt"}),
        }],
        attempts: 1,
    };
    let (provider3, _) = ScriptedPartialProvider::new(vec![Step::Outcome(outcome3)], None);
    let (runner3, display3, cancel3) = env3.runner(provider3, CancelToken::new());
    let report3 = env3
        .run(&runner3, display3, cancel3, "empty-f1", "filtered nothing")
        .await;
    assert_eq!(report3.terminal_state, TerminalState::Failed);
    assert!(partial_model_messages(&env3).is_empty());
    env3.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn served_normal_replies_are_not_duplicated_by_partial_persistence() {
    let env = Env::new("served-no-dup");
    let tool_outcome = ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(20, 5),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![ToolCallDraft {
            call_index: 0,
            tool_name: "fs.read".to_string(),
            arguments: json!({"path": "note.txt"}),
        }],
        attempts: 1,
    };
    let (provider, _) = ScriptedPartialProvider::new(
        vec![
            Step::Outcome(tool_outcome),
            Step::Outcome(text_outcome("clean final answer")),
        ],
        None,
    );
    let (runner, display, cancel) = env.runner(provider, CancelToken::new());
    let report = env
        .run(&runner, display, cancel, "served-p1", "read then answer")
        .await;
    assert_eq!(report.answer, "clean final answer");
    let partials = partial_model_messages(&env);
    assert_eq!(
        partials.len(),
        2,
        "one model_message per served reply, zero partial extras"
    );
    assert_eq!(partials[0]["finishReason"], json!("tool_use"));
    assert_eq!(partials[1]["finishReason"], json!("stop"));
    assert_eq!(
        env.events()
            .iter()
            .filter(|e| e.category == Category::Delivery)
            .count(),
        1
    );
    env.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn cancel_reasoning_only_partial_persists_and_reaches_next_turn_and_cold_store() {
    let env = Env::new("cancel-reasoning-only");
    let partial_reasoning = "reasoning-only fragment the user already watched stream";
    let user_cancel = CancelToken::new();
    let (provider, requests1) = ScriptedPartialProvider::new(
        vec![Step::CancelReasoningOnly {
            reasoning: partial_reasoning.to_string(),
        }],
        Some(user_cancel.clone()),
    );
    let (runner, display, cancel) = env.runner(provider, user_cancel);
    let report = env
        .run(
            &runner,
            display.clone(),
            cancel,
            "cancel-r1",
            "reason only then stop",
        )
        .await;

    assert_eq!(report.terminal_state, TerminalState::Cancelled);
    assert!(report.answer.is_empty(), "no delivered answer on cancel");
    assert_eq!(requests1.lock().expect("req1").len(), 1);
    assert_eq!(
        report.request_usage.len() as u64,
        report.model_calls,
        "no phantom usage row for partial reasoning persistence"
    );

    let events = env.events();
    assert!(!events.iter().any(|e| e.category == Category::Delivery));
    assert!(!events.iter().any(|e| e.category == Category::ToolCall));
    assert!(
        !events.iter().any(|e| e.category == Category::Branch
            && e.payload.get("kind").and_then(Value::as_str) == Some("async_consumed")),
        "no async input receipt confirmed by partial reasoning persistence"
    );

    let partials = partial_model_messages(&env);
    assert_eq!(
        partials.len(),
        1,
        "reasoning-only cancelled partial must persist exactly one ModelMessage: {partials:?}"
    );
    let partial = &partials[0];
    assert_eq!(partial["finishReason"], json!("cancelled"));
    assert!(partial["usage"].is_null());
    let partial_request_id = partial["requestId"]
        .as_str()
        .expect("requestId")
        .to_string();
    assert!(!partial_request_id.is_empty());
    let blocks = partial["blocks"].as_array().expect("blocks");
    assert_eq!(
        blocks.len(),
        1,
        "only the reasoning block, no fabricated text block: {blocks:?}"
    );
    assert_eq!(blocks[0]["kind"], json!("reasoning_text"));
    assert_eq!(blocks[0]["text"], json!(partial_reasoning));

    {
        let text_frames = display.assistant_text_frames.lock().expect("text frames");
        assert!(
            text_frames.is_empty(),
            "no assistant text was streamed or re-emitted: {text_frames:?}"
        );
    }
    {
        let reasoning_frames = display.reasoning_frames.lock().expect("reasoning frames");
        assert_eq!(
            reasoning_frames.len(),
            1,
            "partial reasoning display emitted during stream only, never replayed: {reasoning_frames:?}"
        );
    }

    let (provider2, requests2) = ScriptedPartialProvider::new(
        vec![Step::Outcome(text_outcome("second turn normal answer"))],
        None,
    );
    let (runner2, display2, cancel2) = env.runner(provider2, CancelToken::new());
    env.run(&runner2, display2, cancel2, "cancel-r2", "continue please")
        .await;
    let req2_messages = requests2.lock().expect("req2")[0].clone();
    let next_turn_matches: Vec<&ChatMessage> = req2_messages
        .iter()
        .filter(|m| m.role == Role::Assistant && m.reasoning.contains(partial_reasoning))
        .collect();
    assert_eq!(
        next_turn_matches.len(),
        1,
        "reasoning-only partial must appear once in next turn's model context: {req2_messages:?}"
    );
    let msg2 = next_turn_matches[0];
    assert!(
        msg2.text.contains("partial assistant reasoning")
            && msg2.text.contains("not a finished answer")
    );
    assert!(msg2.tool_calls.is_empty());

    let (provider3, requests3) = ScriptedPartialProvider::new(
        vec![Step::Outcome(text_outcome("third cold turn answer"))],
        None,
    );
    let (runner3, display3, cancel3) = env.runner(provider3, CancelToken::new());
    env.run(&runner3, display3, cancel3, "cancel-r3", "cold check")
        .await;
    let req3_messages = requests3.lock().expect("req3")[0].clone();
    let cold_matches: Vec<&ChatMessage> = req3_messages
        .iter()
        .filter(|m| m.role == Role::Assistant && m.reasoning.contains(partial_reasoning))
        .collect();
    assert_eq!(
        cold_matches.len(),
        1,
        "cold Store assembly must also include the reasoning-only partial once"
    );
    assert!(cold_matches[0].text.contains("not a finished answer"));
    assert_eq!(
        env.events()
            .iter()
            .filter(|e| e.category == Category::ModelMessage
                && e.payload["requestId"] == partial_request_id)
            .count(),
        1,
        "exactly one durable ModelMessage for that requestId"
    );
    env.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn cancel_before_retry_stream_start_persists_first_partial_under_original_request_id() {
    let env = Env::new("partial-before-retry-cancel");
    let first_text = "first attempt partial body user already saw";
    let first_reasoning = "first attempt partial reasoning user saw";
    let user_cancel = CancelToken::new();
    let (provider, _) = ScriptedPartialProvider::new(
        vec![Step::OverflowAfterPartial {
            text: first_text.to_string(),
            reasoning: first_reasoning.to_string(),
        }],
        None,
    );
    let (runner, display, cancel) =
        env.runner_with_request_limit(provider.clone(), user_cancel, Some(3));
    *display.near_limit_cancel.lock().expect("cancel slot") = Some(cancel.clone());
    let report = env
        .run(
            &runner,
            display.clone(),
            cancel,
            "retry-cancel-1",
            "overflow after partial then cancel before retry stream",
        )
        .await;

    assert_eq!(report.terminal_state, TerminalState::Cancelled);
    assert_eq!(
        provider.request_ids.lock().expect("request ids").len(),
        1,
        "second Round must be cancelled before provider.stream starts a new request (via near-limit diagnostic)"
    );
    let first_request_id = provider.request_ids.lock().expect("request ids")[0].clone();
    assert_eq!(
        report.request_usage.len() as u64,
        report.model_calls,
        "no phantom usage booking added by partial persistence"
    );
    let events = env.events();
    assert!(!events.iter().any(|e| e.category == Category::Delivery));
    assert!(!events.iter().any(|e| e.category == Category::ToolCall));
    let cancel_resolution = events
        .iter()
        .find(|e| e.category == Category::CancelResolution)
        .expect("cancel resolution event");
    assert_eq!(
        cancel_resolution.payload["modelCallsAfterCancel"],
        json!(0),
        "no model calls after cancel"
    );

    let partials = partial_model_messages(&env);
    assert_eq!(
        partials.len(),
        1,
        "cancel before retry stream starts must still persist previous partial: {partials:?}"
    );
    assert_eq!(
        partials[0]["requestId"],
        json!(first_request_id),
        "previous partial keeps its original attempt requestId"
    );
    assert_ne!(partials[0]["finishReason"], json!("stop"));
    let text_in_blocks: String = partials[0]["blocks"]
        .as_array()
        .expect("blocks")
        .iter()
        .filter(|b| b["kind"] == "text")
        .filter_map(|b| b["text"].as_str())
        .collect();
    assert_eq!(text_in_blocks, first_text);

    let (provider2, requests2) =
        ScriptedPartialProvider::new(vec![Step::Outcome(text_outcome("next turn answer"))], None);
    let (runner2, display2, cancel2) = env.runner(provider2, CancelToken::new());
    env.run(&runner2, display2, cancel2, "retry-cancel-2", "next turn")
        .await;
    let req2_messages = requests2.lock().expect("req2")[0].clone();
    assert_eq!(count_assistant_containing(&req2_messages, first_text), 1);
    let found = req2_messages
        .iter()
        .find(|m| m.role == Role::Assistant && m.text.contains(first_text))
        .expect("partial assistant message");
    assert!(found.reasoning.contains(first_reasoning));
    assert!(found.text.contains("interrupted"));
    assert!(found.tool_calls.is_empty());

    let (provider3, requests3) =
        ScriptedPartialProvider::new(vec![Step::Outcome(text_outcome("cold turn answer"))], None);
    let (runner3, display3, cancel3) = env.runner(provider3, CancelToken::new());
    env.run(&runner3, display3, cancel3, "retry-cancel-3", "cold turn")
        .await;
    let req3_messages = requests3.lock().expect("req3")[0].clone();
    assert_eq!(count_assistant_containing(&req3_messages, first_text), 1);
    assert_eq!(
        env.events()
            .iter()
            .filter(|e| e.category == Category::ModelMessage
                && e.payload["requestId"] == first_request_id)
            .count(),
        1
    );
    env.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn once_retry_stream_starts_previous_partial_is_not_carried_into_it() {
    let env = Env::new("old-partial-not-carried-into-retry");
    let first_text = "attempt one partial text shown once";
    let user_cancel = CancelToken::new();
    let (provider, _) = ScriptedPartialProvider::new(
        vec![
            Step::MalformedAfterPartial {
                text: first_text.to_string(),
                reasoning: "attempt one reasoning".to_string(),
            },
            Step::CancelAfterPartial {
                text: String::new(),
                reasoning: String::new(),
                emit_unconfirmed_tool: false,
            },
        ],
        Some(user_cancel.clone()),
    );
    let (runner, display, cancel) = env.runner(provider.clone(), user_cancel);
    let report = env
        .run(
            &runner,
            display,
            cancel,
            "carry-1",
            "malformed partial then retry stream starts",
        )
        .await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Cancelled,
        "reason codes: {:?}, request ids: {:?}",
        report.reason_codes,
        provider.request_ids.lock().expect("request ids")
    );
    assert_eq!(
        provider.request_ids.lock().expect("request ids").len(),
        2,
        "second Round stream really started before cancellation"
    );
    let turn2_model_messages: Vec<EventEnvelope> = env
        .events()
        .into_iter()
        .filter(|e| {
            e.category == Category::ModelMessage
                && e.identity.turn_id.as_deref() == Some("turn:carry-1")
        })
        .collect();
    assert!(
        turn2_model_messages.is_empty(),
        "once the second stream started, superseded attempt-1 partial must not leak: {turn2_model_messages:?}"
    );
    assert!(
        !env.events().iter().any(|e| e.category == Category::Delivery
            && e.identity.turn_id.as_deref() == Some("turn:carry-1")),
        "no Delivery on cancelled second attempt"
    );
    let cancel_resolution = env
        .events()
        .into_iter()
        .find(|e| {
            e.category == Category::CancelResolution
                && e.identity.turn_id.as_deref() == Some("turn:carry-1")
        })
        .expect("cancel resolution for turn 2");
    assert_eq!(cancel_resolution.payload["modelCallsAfterCancel"], json!(0));
    env.cleanup();
}
