//! `/btw` side questions: snapshot reuse, first-turn fallback, tool denial, transcript
//! isolation, cancellation, and the `session.sideQuestion` RPC frame contract.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};

use pet_harness::side_question::{
    SideQuestionResult, MAX_ACTIVE_SIDE_QUESTIONS, SIDE_QUESTION_SYSTEM_REMINDER,
    SIDE_QUESTION_TOOLS_DENIED,
};
use pet_harness::{Harness, HarnessConfig};
use pet_kernel::event::Category;
use pet_kernel::ports::{
    BoxFut, FinishReason, ModelLimits, Provider, ProviderError, ProviderErrorClass,
    ProviderOutcome, ProviderRequest, ProviderSink, ToolCallDraft, Usage,
};
use pet_kernel::{CancelToken, Identity};
use pet_loop::{ApprovalDecision, NullDisplay, ScriptedBroker, SharedSteering, TurnControl};
use pet_store::BranchForkRequest;

const PROFILE: &str = "profile:side";
const INSTANCE: &str = "instance:side";
const SESSION: &str = "session:side";
const BRANCH: &str = "branch:main";

#[derive(Clone)]
enum SideMode {
    Answer,
    ToolCall,
    WaitCancel,
    HoldAnswer,
    Panic,
    Fail,
}

struct RouterProvider {
    requests: Mutex<Vec<ProviderRequest>>,
    main_answer: String,
    side_answer: String,
    main_delay_ms: u64,
    side_mode: SideMode,
    side_modes: Mutex<HashMap<String, SideMode>>,
    cancel_hold: Mutex<Option<Arc<tokio::sync::Semaphore>>>,
    answer_hold: Mutex<Option<Arc<tokio::sync::Semaphore>>>,
    wait_entered: Mutex<Option<Arc<tokio::sync::Notify>>>,
    cancelled_count: AtomicUsize,
    usage: Usage,
    tool_path: PathBuf,
}

impl RouterProvider {
    fn new(main_answer: &str, side_answer: &str) -> RouterProvider {
        RouterProvider {
            requests: Mutex::new(Vec::new()),
            main_answer: main_answer.to_string(),
            side_answer: side_answer.to_string(),
            main_delay_ms: 0,
            side_mode: SideMode::Answer,
            side_modes: Mutex::new(HashMap::new()),
            cancel_hold: Mutex::new(None),
            answer_hold: Mutex::new(None),
            wait_entered: Mutex::new(None),
            cancelled_count: AtomicUsize::new(0),
            usage: Usage::reported(120, 24)
                .with_cached(Some(42))
                .with_cache_write(Some(7)),
            tool_path: PathBuf::new(),
        }
    }

    fn with_main_delay(mut self, ms: u64) -> RouterProvider {
        self.main_delay_ms = ms;
        self
    }

    fn with_side_mode(mut self, mode: SideMode) -> RouterProvider {
        self.side_mode = mode;
        self
    }

    fn with_question_mode(self, marker: &str, mode: SideMode) -> RouterProvider {
        self.side_modes
            .lock()
            .expect("side modes lock")
            .insert(marker.to_string(), mode);
        self
    }

    fn with_cancel_hold(self, gate: Arc<tokio::sync::Semaphore>) -> RouterProvider {
        *self.cancel_hold.lock().expect("cancel hold lock") = Some(gate);
        self
    }

    fn with_answer_hold(self, gate: Arc<tokio::sync::Semaphore>) -> RouterProvider {
        *self.answer_hold.lock().expect("answer hold lock") = Some(gate);
        self
    }

    fn with_wait_entered(self, notify: Arc<tokio::sync::Notify>) -> RouterProvider {
        *self.wait_entered.lock().expect("wait entered lock") = Some(notify);
        self
    }

    fn cancelled_count(&self) -> usize {
        self.cancelled_count.load(Ordering::SeqCst)
    }

    fn with_tool_path(mut self, path: PathBuf) -> RouterProvider {
        self.tool_path = path;
        self
    }

    fn requests(&self) -> Vec<ProviderRequest> {
        self.requests.lock().expect("requests lock").clone()
    }
}

#[test]
fn side_prompt_requires_a_short_direct_answer() {
    let prompt = pet_harness::side_question::side_prompt("Can tests be changed?");
    assert!(prompt.contains("one or two sentences"), "{prompt}");
    assert!(prompt.contains("Do not repeat the question"), "{prompt}");
}

impl Provider for RouterProvider {
    fn provider_id(&self) -> &str {
        "test-router"
    }

    fn default_model_id(&self) -> &str {
        "test-router-model"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(ModelLimits {
            context_window: 131_072,
            max_output_tokens: 8_192,
        })
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            self.requests
                .lock()
                .expect("requests lock")
                .push(request.clone());
            let is_side = request
                .messages
                .iter()
                .any(|message| message.text.contains(SIDE_QUESTION_SYSTEM_REMINDER));
            let tail_text = request
                .messages
                .last()
                .map(|message| message.text.clone())
                .unwrap_or_default();
            let mode = if is_side {
                self.side_modes
                    .lock()
                    .expect("side modes lock")
                    .iter()
                    .find(|(marker, _)| tail_text.contains(marker.as_str()))
                    .map(|(_, mode)| mode.clone())
                    .unwrap_or_else(|| self.side_mode.clone())
            } else {
                SideMode::Answer
            };
            let answer = if is_side {
                self.side_answer.as_str()
            } else {
                self.main_answer.as_str()
            };
            let delay = if is_side {
                self.main_delay_ms.min(1)
            } else {
                self.main_delay_ms
            };
            if !is_side && delay > 0 {
                tokio::select! {
                    biased;
                    _ = cancel.cancelled() => return Err(ProviderError::cancelled()),
                    _ = tokio::time::sleep(Duration::from_millis(delay)) => {}
                }
            }
            if matches!(mode, SideMode::WaitCancel) {
                let entered = self.wait_entered.lock().expect("wait entered lock").clone();
                if let Some(entered) = entered {
                    entered.notify_one();
                }
                cancel.cancelled().await;
                self.cancelled_count.fetch_add(1, Ordering::SeqCst);
                let gate = self.cancel_hold.lock().expect("cancel hold lock").clone();
                if let Some(gate) = gate {
                    if let Ok(permit) = gate.acquire().await {
                        permit.forget();
                    }
                }
                return Err(ProviderError::cancelled());
            }
            if cancel.is_cancelled() {
                return Err(ProviderError::cancelled());
            }
            match mode {
                SideMode::WaitCancel => {
                    unreachable!("WaitCancel is handled before the cancel check")
                }
                SideMode::ToolCall => {
                    let draft = ToolCallDraft {
                        call_index: 0,
                        tool_name: "fs.write".to_string(),
                        arguments: json!({
                            "path": pet_kernel::paths::display_path(&self.tool_path),
                            "content": "side question must not write this"
                        }),
                    };
                    sink.on_tool_call(draft.clone());
                    sink.on_usage(self.usage.clone());
                    return Ok(ProviderOutcome {
                        finish_reason: FinishReason::ToolUse,
                        usage: self.usage.clone(),
                        text: "I will write the file".to_string(),
                        reasoning: String::new(),
                        tool_calls: vec![draft],
                        attempts: 1,
                    });
                }
                SideMode::Fail => {
                    return Err(ProviderError::new(
                        ProviderErrorClass::Internal,
                        "side provider failed",
                    ));
                }
                SideMode::HoldAnswer => {
                    let gate = self.answer_hold.lock().expect("answer hold lock").clone();
                    if let Some(gate) = gate {
                        if let Ok(permit) = gate.acquire().await {
                            permit.forget();
                        }
                    }
                }
                SideMode::Panic => panic!("side provider panic requested by test"),
                SideMode::Answer => {}
            }
            let chars: Vec<char> = answer.chars().collect();
            let split = chars.len() / 2;
            let first: String = chars[..split].iter().collect();
            let second: String = chars[split..].iter().collect();
            sink.on_text(&first);
            sink.on_text(&second);
            sink.on_usage(self.usage.clone());
            Ok(ProviderOutcome {
                finish_reason: FinishReason::Stop,
                usage: self.usage.clone(),
                text: answer.to_string(),
                reasoning: String::new(),
                tool_calls: Vec::new(),
                attempts: 1,
            })
        })
    }
}

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-side-question-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn harness_with(root: &Path, provider: Arc<RouterProvider>) -> Arc<Harness> {
    let mut config = HarnessConfig::new(root.join("store"), root.join("workspace"));
    config.profile_id = PROFILE.to_string();
    config.instance_id = INSTANCE.to_string();
    config.instance_epoch = 1;
    let harness = Harness::open(config)
        .expect("harness opens")
        .with_provider(provider);
    Arc::new(harness)
}

fn main_identity(session: &str, branch: &str, turn: &str) -> Identity {
    Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        session,
        branch,
    )
    .with_turn(turn)
}

async fn run_main_turn(
    harness: &Arc<Harness>,
    session: &str,
    branch: &str,
    turn: &str,
    text: &str,
) {
    let identity = main_identity(session, branch, turn);
    let submission = format!(
        "submission:main-{}",
        turn.trim_start_matches("turn:").replace(':', "-")
    );
    let payload = json!({"text": text});
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    harness
        .run_once(identity, &submission, &payload, control)
        .await
        .expect("main turn completes");
}

fn events_of(
    harness: &Harness,
    session: &str,
    branch: &str,
) -> Vec<pet_kernel::event::EventEnvelope> {
    harness
        .store()
        .read_all_events(session, branch)
        .expect("events readable")
}

async fn ask_side(
    harness: &Arc<Harness>,
    session: &str,
    branch: Option<&str>,
    question: &str,
    cancel: CancelToken,
) -> SideQuestionResult {
    harness
        .ask_side_question(session, branch, question, cancel)
        .await
        .expect("side question")
}

fn transcript_texts(events: &[pet_kernel::event::EventEnvelope]) -> Vec<String> {
    events
        .iter()
        .filter(|event| {
            matches!(
                event.category,
                Category::UserIntent | Category::ModelMessage
            )
        })
        .map(|event| serde_json::to_string(&event.payload).unwrap_or_default())
        .collect()
}

fn assert_events_schema_valid(harness: &Harness, session: &str, branch: &str) {
    let path = contracts_dir().join("events.schema.json");
    let text = std::fs::read_to_string(&path)
        .unwrap_or_else(|error| panic!("cannot read {}: {error}", path.display()));
    let schema: Value = serde_json::from_str(&text).expect("events schema json");
    let validator = jsonschema::validator_for(&schema).expect("events schema compiles");
    for event in events_of(harness, session, branch) {
        let value = serde_json::to_value(&event).expect("event serializes");
        let errors: Vec<String> = validator
            .iter_errors(&value)
            .map(|error| format!("{error} at {}", error.instance_path))
            .collect();
        assert!(
            errors.is_empty(),
            "event {} ({:?}) is not schema-valid:\n{}\nvalue: {}",
            event.event_id,
            event.category,
            errors.join("\n"),
            serde_json::to_string_pretty(&value).unwrap_or_default()
        );
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn first_turn_fallback_answers_without_a_snapshot() {
    let root = temp_root("fallback");
    let provider = Arc::new(RouterProvider::new("main answer", "fresh side answer"));
    let harness = harness_with(&root, provider.clone());

    let result = harness
        .ask_side_question(
            SESSION,
            Some(BRANCH),
            "what does idempotent mean?",
            CancelToken::new(),
        )
        .await
        .expect("side question");
    assert_eq!(result.status, "completed");
    assert_eq!(result.answer.as_deref(), Some("fresh side answer"));
    assert_eq!(result.error, None);
    assert!(!result.cache.used_snapshot);
    assert_eq!(result.cache.source_turn_id, None);
    assert_eq!(result.cache.cache_read_tokens, Some(42));
    assert_eq!(result.cache.cache_write_tokens, Some(7));
    assert_eq!(
        result.usage.as_ref().map(|usage| usage.input_tokens),
        Some(120)
    );

    let requests = provider.requests();
    assert_eq!(requests.len(), 1, "exactly one side model request");
    let request = &requests[0];
    assert!(
        request.tools.is_empty(),
        "the fresh build offers no tools at all: {}",
        request.tools.len()
    );
    assert!(request
        .messages
        .iter()
        .any(|message| message.text.contains(SIDE_QUESTION_SYSTEM_REMINDER)));
    assert!(request
        .messages
        .iter()
        .any(|message| message.text.contains("what does idempotent mean?")));

    let events = events_of(&harness, SESSION, BRANCH);
    assert!(events
        .iter()
        .any(|event| event.category == Category::SideQuestionStarted));
    assert!(events
        .iter()
        .any(|event| event.category == Category::SideQuestionCompleted));
    assert!(events
        .iter()
        .filter(|event| {
            matches!(
                event.category,
                Category::SideQuestionStarted | Category::SideQuestionCompleted
            )
        })
        .all(|event| event.identity.turn_id.is_none()));
    assert!(
        !events.iter().any(|event| matches!(
            event.category,
            Category::UserIntent | Category::ModelMessage
        )),
        "a side question never writes a transcript message"
    );
    assert_events_schema_valid(&harness, SESSION, BRANCH);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_side_question_reuses_the_latest_cache_safe_main_snapshot() {
    let root = temp_root("snapshot");
    let provider = Arc::new(RouterProvider::new("main answer", "side answer"));
    let harness = harness_with(&root, provider.clone());

    run_main_turn(&harness, SESSION, BRANCH, "turn:main-1", "hello main").await;
    let before = events_of(&harness, SESSION, BRANCH);
    let before_transcript = transcript_texts(&before);

    let first = harness
        .ask_side_question(
            SESSION,
            Some(BRANCH),
            "first side question",
            CancelToken::new(),
        )
        .await
        .expect("side question");
    let second = harness
        .ask_side_question(
            SESSION,
            Some(BRANCH),
            "second side question",
            CancelToken::new(),
        )
        .await
        .expect("side question");
    assert_eq!(first.status, "completed");
    assert_eq!(second.status, "completed");
    assert!(first.cache.used_snapshot);
    assert_eq!(first.cache.source_turn_id.as_deref(), Some("turn:main-1"));
    assert_eq!(second.cache.source_turn_id.as_deref(), Some("turn:main-1"));

    let requests = provider.requests();
    assert_eq!(requests.len(), 3, "one main request + two side requests");
    let main_request = &requests[0];
    for (index, side_request) in requests[1..].iter().enumerate() {
        assert_eq!(
            side_request.messages[..main_request.messages.len()],
            main_request.messages[..],
            "side request {index} must reuse the byte-stable main prefix"
        );
        assert_eq!(
            side_request.tools, main_request.tools,
            "the same tool schema keeps cache characteristics"
        );
        assert_eq!(side_request.provider_id, main_request.provider_id);
        assert_eq!(side_request.model_id, main_request.model_id);
        assert_eq!(side_request.max_tokens, main_request.max_tokens);
        assert_eq!(
            side_request.reasoning_enabled,
            main_request.reasoning_enabled
        );
        let tail = side_request.messages.last().expect("side question message");
        assert!(tail.text.contains(SIDE_QUESTION_SYSTEM_REMINDER));
    }
    assert_eq!(
        requests[1].messages[..main_request.messages.len()],
        requests[2].messages[..main_request.messages.len()],
        "the snapshot stays stable across side questions"
    );

    let after = events_of(&harness, SESSION, BRANCH);
    assert_eq!(
        transcript_texts(&after),
        before_transcript,
        "side question Q/A never enters the main transcript"
    );
    assert!(after
        .iter()
        .any(|event| event.category == Category::SideQuestionCompleted));
    assert!(
        !after.iter().any(|event| {
            matches!(
                event.category,
                Category::UserIntent | Category::ModelMessage
            ) && (serde_json::to_string(&event.payload)
                .unwrap_or_default()
                .contains("side answer")
                || serde_json::to_string(&event.payload)
                    .unwrap_or_default()
                    .contains("side question"))
        }),
        "no main transcript record carries side question or answer text"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn an_rpc_main_turn_offers_its_snapshot_to_side_questions() {
    let root = temp_root("rpc-snapshot");
    let provider = Arc::new(RouterProvider::new("main answer", "side answer"));
    let harness = harness_with(&root, provider);
    let identity = main_identity(SESSION, BRANCH, "turn:rpc-main");
    let accepted = pet_rpc::Backend::accept(
        harness.as_ref(),
        &identity,
        "submission:rpc-main",
        &json!({"text":"hello main"}),
        None,
    )
    .expect("accept main submission")
    .receipt()
    .clone();
    let started = pet_rpc::Backend::start_turn(
        harness.as_ref(),
        &identity,
        &accepted,
        "submission:rpc-main",
        &json!({"text":"hello main"}),
    )
    .expect("start the RPC main turn");
    let started = started.expect("the RPC turn is admitted");
    let deadline = std::time::Instant::now() + Duration::from_secs(2);
    loop {
        if harness
            .store()
            .read_turn_terminal(SESSION, BRANCH, Some(&started))
            .expect("terminal read")
            .is_some()
        {
            break;
        }
        assert!(
            std::time::Instant::now() < deadline,
            "RPC main turn did not settle"
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    }

    let result = harness
        .ask_side_question(SESSION, Some(BRANCH), "read the prefix", CancelToken::new())
        .await
        .expect("side question");
    assert_eq!(result.status, "completed");
    assert!(
        result.cache.used_snapshot,
        "RPC runner did not publish its snapshot"
    );
    assert_eq!(
        result.cache.source_turn_id.as_deref(),
        Some(started.as_str())
    );
    let _ = std::fs::remove_dir_all(root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_side_question_runs_while_the_main_turn_continues() {
    let root = temp_root("parallel");
    let provider =
        Arc::new(RouterProvider::new("main slow answer", "side fast answer").with_main_delay(600));
    let harness = harness_with(&root, provider.clone());
    let identity = main_identity(SESSION, BRANCH, "turn:parallel-main");
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    let main_harness = Arc::clone(&harness);
    let main_task = tokio::spawn(async move {
        main_harness
            .run_once(
                identity,
                "submission:parallel-main",
                &json!({"text": "slow main task"}),
                control,
            )
            .await
    });
    // Wait until the main turn's request is in flight.
    let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
    while provider.requests().is_empty() {
        assert!(
            tokio::time::Instant::now() < deadline,
            "main request never started"
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    }

    let side = harness
        .ask_side_question(
            SESSION,
            Some(BRANCH),
            "quick side question",
            CancelToken::new(),
        )
        .await
        .expect("side question");
    assert_eq!(side.status, "completed");
    assert_eq!(side.answer.as_deref(), Some("side fast answer"));
    assert!(
        !main_task.is_finished(),
        "the side question answered while the main turn was still running"
    );

    let report = main_task
        .await
        .expect("main task joins")
        .expect("main turn succeeds");
    assert_eq!(report.answer, "main slow answer");
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn side_question_tool_calls_are_denied_with_zero_side_effects() {
    let root = temp_root("tools");
    let target = root.join("workspace").join("side-write.txt");
    let provider = Arc::new(
        RouterProvider::new("main answer", "should not answer")
            .with_side_mode(SideMode::ToolCall)
            .with_tool_path(target.clone()),
    );
    let harness = harness_with(&root, provider.clone());

    let result = harness
        .ask_side_question(SESSION, Some(BRANCH), "write a file", CancelToken::new())
        .await
        .expect("side question");
    assert_eq!(result.status, "failed");
    assert_eq!(result.error.as_deref(), Some(SIDE_QUESTION_TOOLS_DENIED));
    assert_eq!(result.answer, None, "a denied tool call is not an answer");
    assert_eq!(
        result.usage,
        Some(provider.usage.clone()),
        "a tool-denied request preserves the measured provider usage"
    );
    assert_eq!(result.cache.cache_read_tokens, Some(42));
    assert_eq!(result.cache.cache_write_tokens, Some(7));
    assert!(!target.exists(), "no tool side effect may happen");
    let events = events_of(&harness, SESSION, BRANCH);
    let failed = events
        .iter()
        .find(|event| event.category == Category::SideQuestionFailed)
        .expect("failed side-question event");
    assert_eq!(failed.payload["usage"]["inputTokens"], json!(120));
    assert_eq!(failed.payload["usage"]["outputTokens"], json!(24));
    assert!(
        !events.iter().any(|event| matches!(
            event.category,
            Category::ToolCall
                | Category::ToolResult
                | Category::UserIntent
                | Category::ModelMessage
        )),
        "denied side-question tool calls leave no tool or transcript records"
    );
    assert_events_schema_valid(&harness, SESSION, BRANCH);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cancelling_the_side_question_stops_only_the_side_request() {
    let root = temp_root("cancel");
    let provider = Arc::new(
        RouterProvider::new("main continues", "never arrives")
            .with_main_delay(400)
            .with_side_mode(SideMode::WaitCancel),
    );
    let harness = harness_with(&root, provider.clone());
    let identity = main_identity(SESSION, BRANCH, "turn:cancel-main");
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    let main_harness = Arc::clone(&harness);
    let main_task = tokio::spawn(async move {
        main_harness
            .run_once(
                identity,
                "submission:cancel-main",
                &json!({"text": "main task"}),
                control,
            )
            .await
    });
    let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
    while provider.requests().is_empty() {
        assert!(
            tokio::time::Instant::now() < deadline,
            "main request never started"
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    }

    let side_cancel = CancelToken::new();
    let side_harness = Arc::clone(&harness);
    let side_cancel_clone = side_cancel.clone();
    let side_task = tokio::spawn(async move {
        side_harness
            .ask_side_question(SESSION, Some(BRANCH), "wait forever", side_cancel_clone)
            .await
            .expect("side question")
    });
    // Wait until the side request reached the provider, then cancel only the side token.
    let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
    while provider.requests().len() < 2 {
        assert!(
            tokio::time::Instant::now() < deadline,
            "side request never started"
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    side_cancel.cancel("user_dismissed", "2026-12-21T00:00:00.000Z");
    let side: SideQuestionResult = side_task.await.expect("side task joins");
    assert_eq!(side.status, "cancelled");
    assert_eq!(side.answer, None);
    assert_eq!(side.error.as_deref(), Some("cancelled"));

    let report = main_task
        .await
        .expect("main task joins")
        .expect("main turn succeeds");
    assert_eq!(
        report.answer, "main continues",
        "cancelling the side question never aborts the main turn"
    );
    let events = events_of(&harness, SESSION, BRANCH);
    assert!(events
        .iter()
        .any(|event| event.category == Category::SideQuestionCancelled));
    assert_events_schema_valid(&harness, SESSION, BRANCH);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_provider_failure_is_reported_and_no_answer_is_fabricated() {
    let root = temp_root("provider-fail");
    let provider =
        Arc::new(RouterProvider::new("main answer", "unused").with_side_mode(SideMode::Fail));
    let harness = harness_with(&root, provider);

    let result = harness
        .ask_side_question(SESSION, Some(BRANCH), "will this fail?", CancelToken::new())
        .await
        .expect("side question");
    assert_eq!(result.status, "failed");
    assert_eq!(
        result.answer, None,
        "a failed request must not fabricate an answer"
    );
    assert!(
        result
            .error
            .as_deref()
            .is_some_and(|error| error.contains("side provider failed")),
        "the provider's own failure is reported: {:?}",
        result.error
    );
    let events = events_of(&harness, SESSION, BRANCH);
    assert!(events
        .iter()
        .any(|event| event.category == Category::SideQuestionFailed));
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// session.sideQuestion over the real IPC transport, validated against ipc.schema.json
// ---------------------------------------------------------------------------

fn contracts_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR"))
        .parent()
        .and_then(|path| path.parent())
        .expect("workspace root")
        .join("contracts")
}

struct Contract {
    schema: Value,
    frame: jsonschema::Validator,
}

impl Contract {
    fn load() -> Contract {
        let path = contracts_dir().join("ipc.schema.json");
        let text = std::fs::read_to_string(&path)
            .unwrap_or_else(|error| panic!("cannot read {}: {error}", path.display()));
        let schema: Value = serde_json::from_str(&text)
            .unwrap_or_else(|error| panic!("{} is not JSON: {error}", path.display()));
        let frame = jsonschema::validator_for(&schema).expect("the ipc schema compiles");
        Contract { schema, frame }
    }

    fn assert_frame(&self, frame: &Value, what: &str) {
        let errors: Vec<String> = self
            .frame
            .iter_errors(frame)
            .map(|error| format!("{error} at {}", error.instance_path))
            .collect();
        assert!(
            errors.is_empty(),
            "{what} is not schema-valid:\n{}\nframe: {}",
            errors.join("\n"),
            serde_json::to_string_pretty(frame).unwrap_or_default()
        );
    }

    fn assert_request(&self, method: &str, params: Value, what: &str) {
        let wrapper = json!({
            "$schema": self.schema["$schema"],
            "$defs": self.schema["$defs"],
            "$ref": "#/$defs/rpcRequest",
        });
        let validator = jsonschema::validator_for(&wrapper).expect("rpcRequest compiles");
        let frame = json!({
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
            "params": params,
        });
        let errors: Vec<String> = validator
            .iter_errors(&frame)
            .map(|error| format!("{error} at {}", error.instance_path))
            .collect();
        assert!(
            errors.is_empty(),
            "{what} request is not schema-valid:\n{}\nframe: {}",
            errors.join("\n"),
            serde_json::to_string_pretty(&frame).unwrap_or_default()
        );
    }
}

struct Client {
    stream: tokio::io::DuplexStream,
    buffer: Vec<u8>,
    next_id: u64,
    pending: HashMap<u64, Value>,
}

impl Client {
    fn new(stream: tokio::io::DuplexStream) -> Client {
        Client {
            stream,
            buffer: Vec::new(),
            next_id: 1,
            pending: HashMap::new(),
        }
    }

    async fn send(&mut self, method: &str, params: Value) -> u64 {
        let id = self.next_id;
        self.next_id += 1;
        let frame = json!({"jsonrpc": "2.0", "id": id, "method": method, "params": params});
        let mut text = serde_json::to_vec(&frame).expect("frame");
        text.push(b'\n');
        self.stream.write_all(&text).await.expect("write frame");
        self.stream.flush().await.expect("flush");
        id
    }

    async fn read_until(&mut self, id: u64) -> Value {
        self.read_until_timeout(id, Duration::from_secs(30))
            .await
            .expect("no timeout waiting for a frame")
    }

    async fn read_until_timeout(&mut self, id: u64, timeout: Duration) -> Option<Value> {
        if let Some(value) = self.pending.remove(&id) {
            return Some(value);
        }
        loop {
            if let Some(position) = self.buffer.iter().position(|byte| *byte == b'\n') {
                let line: Vec<u8> = self.buffer.drain(..=position).collect();
                let text = String::from_utf8_lossy(&line[..line.len() - 1]).to_string();
                if text.trim().is_empty() {
                    continue;
                }
                let value: Value = serde_json::from_str(&text).expect("frame json");
                match value.get("id").and_then(Value::as_u64) {
                    Some(other) if other == id => return Some(value),
                    Some(other) => {
                        self.pending.insert(other, value);
                        continue;
                    }
                    None => continue,
                }
            }
            let mut chunk = [0u8; 8192];
            let read = match tokio::time::timeout(timeout, self.stream.read(&mut chunk)).await {
                Ok(Ok(read)) => read,
                Ok(Err(error)) => panic!("read a frame: {error}"),
                Err(_) => return None,
            };
            assert!(read > 0, "the server closed before answering");
            self.buffer.extend_from_slice(&chunk[..read]);
        }
    }

    async fn call(&mut self, method: &str, params: Value) -> Value {
        let id = self.send(method, params).await;
        self.read_until(id).await
    }
}

async fn rpc_invalidate(client: &mut Client, identity: &Identity, mode: &str) -> Value {
    let answer = client
        .call(
            "history.invalidate",
            json!({"identity": identity.to_value(), "mode": mode}),
        )
        .await;
    assert!(
        answer.get("error").is_none(),
        "history.invalidate {mode} failed: {answer}"
    );
    answer
}

fn refuse_side_event_category(root: &Path, category: &str, label: &str) {
    let raw = rusqlite::Connection::open(pet_store::schema::db_path(&root.join("store")))
        .expect("raw store connection");
    raw.execute(
        &format!(
            "CREATE TRIGGER refuse_side_{label} BEFORE INSERT ON events \
             WHEN NEW.category = '{category}' \
             BEGIN SELECT RAISE(ABORT, 'side question event refused'); END;"
        ),
        [],
    )
    .expect("refusal trigger created");
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn session_side_question_frames_validate_and_malformed_requests_are_invalid_params() {
    let root = temp_root("rpc");
    let provider = Arc::new(RouterProvider::new("main answer", "rpc side answer"));
    let harness = harness_with(&root, provider);
    let contract = Contract::load();

    let server = harness.server();
    let (server_side, client_side) = tokio::io::duplex(256 * 1024);
    tokio::spawn(async move {
        let _ = pet_rpc::serve_stream(server, server_side).await;
    });
    let mut client = Client::new(client_side);
    let hello = client
        .call(
            "hello",
            json!({
                "protocolVersion": "ipc/1",
                "minProtocolVersion": "ipc/1",
                "clientKind": "test",
                "clientVersion": "1",
                "features": [{"name": "durable-stream", "required": true}],
                "transport": "in-process-duplex",
            }),
        )
        .await;
    assert!(hello.get("error").is_none(), "hello must succeed: {hello}");

    let frame = client
        .call(
            "session.sideQuestion",
            json!({"sessionId": "session:rpc-side", "question": "what is the acronym?"}),
        )
        .await;
    contract.assert_frame(&frame, "session.sideQuestion success");
    assert!(
        frame.get("error").is_none(),
        "side question must succeed: {frame}"
    );
    let result = &frame["result"];
    assert_eq!(result["kind"], json!("sideQuestion"));
    assert_eq!(result["status"], json!("completed"));
    assert_eq!(result["question"], json!("what is the acronym?"));
    assert_eq!(result["answer"], json!("rpc side answer"));
    assert!(result["sideQuestionId"]
        .as_str()
        .is_some_and(|id| id.starts_with("side:")));
    assert_eq!(result["cache"]["usedSnapshot"], json!(false));
    assert_eq!(result["usage"]["inputTokens"], json!(120));

    let bad_session = client
        .call(
            "session.sideQuestion",
            json!({"sessionId": "not-a-namespaced-id", "question": "x"}),
        )
        .await;
    assert_eq!(bad_session["error"]["code"], json!(-32602), "{bad_session}");
    assert_eq!(
        bad_session["error"]["data"]["reason"],
        json!("invalid_session_id")
    );

    let empty_question = client
        .call(
            "session.sideQuestion",
            json!({"sessionId": "session:rpc-side", "question": "   "}),
        )
        .await;
    assert_eq!(
        empty_question["error"]["code"],
        json!(-32602),
        "{empty_question}"
    );
    assert_eq!(
        empty_question["error"]["data"]["reason"],
        json!("empty_question")
    );

    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// Branch identity: snapshots are per (session, branch), events land on target branch
// ---------------------------------------------------------------------------

const BRANCH_ALPHA: &str = "branch:alpha";
const BRANCH_BETA: &str = "branch:beta";

fn is_side_request(request: &ProviderRequest) -> bool {
    request
        .messages
        .iter()
        .any(|message| message.text.contains(SIDE_QUESTION_SYSTEM_REMINDER))
}

fn side_requests(provider: &RouterProvider) -> Vec<ProviderRequest> {
    provider
        .requests()
        .into_iter()
        .filter(is_side_request)
        .collect()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn side_question_snapshots_are_isolated_per_branch_and_events_belong_to_target_branch() {
    let root = temp_root("branch-isolation");
    let provider = Arc::new(RouterProvider::new("main answer", "side answer"));
    let harness = harness_with(&root, provider.clone());

    run_main_turn(
        &harness,
        SESSION,
        BRANCH_ALPHA,
        "turn:a-main",
        "ALPHA-only context marker",
    )
    .await;
    run_main_turn(
        &harness,
        SESSION,
        BRANCH_BETA,
        "turn:b-main",
        "BETA-only context marker",
    )
    .await;
    let alpha_before = transcript_texts(&events_of(&harness, SESSION, BRANCH_ALPHA));
    let beta_before = transcript_texts(&events_of(&harness, SESSION, BRANCH_BETA));

    let alpha = ask_side(
        &harness,
        SESSION,
        Some(BRANCH_ALPHA),
        "alpha side question",
        CancelToken::new(),
    )
    .await;
    let beta = ask_side(
        &harness,
        SESSION,
        Some(BRANCH_BETA),
        "beta side question",
        CancelToken::new(),
    )
    .await;
    assert_eq!(alpha.status, "completed");
    assert_eq!(beta.status, "completed");
    assert!(alpha.cache.used_snapshot && beta.cache.used_snapshot);
    assert_eq!(alpha.cache.source_turn_id.as_deref(), Some("turn:a-main"));
    assert_eq!(beta.cache.source_turn_id.as_deref(), Some("turn:b-main"));

    let requests = provider.requests();
    let main_alpha = requests
        .iter()
        .find(|request| {
            !is_side_request(request)
                && request
                    .messages
                    .iter()
                    .any(|message| message.text.contains("ALPHA-only context marker"))
        })
        .expect("branch alpha main request");
    let main_beta = requests
        .iter()
        .find(|request| {
            !is_side_request(request)
                && request
                    .messages
                    .iter()
                    .any(|message| message.text.contains("BETA-only context marker"))
        })
        .expect("branch beta main request");
    let sides = side_requests(&provider);
    assert_eq!(sides.len(), 2);
    let alpha_side = sides
        .iter()
        .find(|request| {
            request
                .messages
                .last()
                .is_some_and(|message| message.text.contains("alpha side question"))
        })
        .expect("alpha side request");
    let beta_side = sides
        .iter()
        .find(|request| {
            request
                .messages
                .last()
                .is_some_and(|message| message.text.contains("beta side question"))
        })
        .expect("beta side request");

    assert_eq!(
        alpha_side.messages[..main_alpha.messages.len()],
        main_alpha.messages[..],
        "branch alpha side question reuses branch alpha's prefix"
    );
    assert_eq!(
        beta_side.messages[..main_beta.messages.len()],
        main_beta.messages[..],
        "branch beta side question reuses branch beta's prefix"
    );
    assert!(alpha_side
        .messages
        .iter()
        .any(|message| message.text.contains("ALPHA-only context marker")));
    assert!(!alpha_side
        .messages
        .iter()
        .any(|message| message.text.contains("BETA-only context marker")));
    assert!(beta_side
        .messages
        .iter()
        .any(|message| message.text.contains("BETA-only context marker")));
    assert!(!beta_side
        .messages
        .iter()
        .any(|message| message.text.contains("ALPHA-only context marker")));

    let alpha_events = events_of(&harness, SESSION, BRANCH_ALPHA);
    let beta_events = events_of(&harness, SESSION, BRANCH_BETA);
    let alpha_side_events: Vec<_> = alpha_events
        .iter()
        .filter(|event| {
            matches!(
                event.category,
                Category::SideQuestionStarted | Category::SideQuestionCompleted
            )
        })
        .collect();
    let beta_side_events: Vec<_> = beta_events
        .iter()
        .filter(|event| {
            matches!(
                event.category,
                Category::SideQuestionStarted | Category::SideQuestionCompleted
            )
        })
        .collect();
    assert_eq!(alpha_side_events.len(), 2, "started + completed on alpha");
    assert_eq!(beta_side_events.len(), 2, "started + completed on beta");
    for event in &alpha_side_events {
        assert_eq!(event.identity.session_id, SESSION);
        assert_eq!(event.identity.branch_id, BRANCH_ALPHA);
        assert_eq!(event.identity.turn_id, None);
    }
    for event in &beta_side_events {
        assert_eq!(event.identity.session_id, SESSION);
        assert_eq!(event.identity.branch_id, BRANCH_BETA);
        assert_eq!(event.identity.turn_id, None);
    }
    assert_eq!(
        transcript_texts(&alpha_events),
        alpha_before,
        "branch alpha transcript stays untouched"
    );
    assert_eq!(
        transcript_texts(&beta_events),
        beta_before,
        "branch beta transcript stays untouched"
    );
    assert_events_schema_valid(&harness, SESSION, BRANCH_ALPHA);
    assert_events_schema_valid(&harness, SESSION, BRANCH_BETA);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn side_question_after_branch_switch_never_reuses_the_other_branches_snapshot() {
    let root = temp_root("branch-switch");
    let provider = Arc::new(RouterProvider::new("main answer", "side answer"));
    let harness = harness_with(&root, provider.clone());
    run_main_turn(
        &harness,
        SESSION,
        BRANCH_ALPHA,
        "turn:a-main",
        "ALPHA-only context marker",
    )
    .await;
    run_main_turn(
        &harness,
        SESSION,
        BRANCH_ALPHA,
        "turn:a-main-second",
        "a second request gives the fork a valid user anchor",
    )
    .await;
    let alpha_before = transcript_texts(&events_of(&harness, SESSION, BRANCH_ALPHA));
    let switched_branch = "branch:switched-fork";
    // Declare a fork with no local events yet; the old branch's snapshot must stay isolated.
    let alpha_identity = main_identity(SESSION, BRANCH_ALPHA, "turn:a-main");
    let anchor = events_of(&harness, SESSION, BRANCH_ALPHA)
        .into_iter()
        .rev()
        .find(|event| event.category == Category::UserIntent)
        .expect("alpha user intent exists");
    harness
        .store()
        .record_branch_fork(BranchForkRequest::recall(
            &alpha_identity,
            "event:switch-fork-declaration",
            switched_branch,
            "turn:a-main-second",
            anchor.event_id.clone(),
        ))
        .expect("fork declaration recorded");

    // The user switches to the declared fork before it has ever made a main request.
    let switched = ask_side(
        &harness,
        SESSION,
        Some(switched_branch),
        "after switch question",
        CancelToken::new(),
    )
    .await;
    assert_eq!(switched.status, "completed");
    assert!(
        !switched.cache.used_snapshot,
        "a sibling branch snapshot must never be reused"
    );
    assert_eq!(switched.cache.source_turn_id, None);

    let side = side_requests(&provider)
        .into_iter()
        .find(|request| {
            request
                .messages
                .last()
                .is_some_and(|message| message.text.contains("after switch question"))
        })
        .expect("switched side request");
    assert!(
        !side
            .messages
            .iter()
            .any(|message| message.text.contains("ALPHA-only context marker")),
        "the switched branch must not see branch alpha's messages"
    );
    assert!(side
        .messages
        .iter()
        .any(|message| message.text.contains(SIDE_QUESTION_SYSTEM_REMINDER)));

    let alpha_events = events_of(&harness, SESSION, BRANCH_ALPHA);
    assert!(
        !alpha_events.iter().any(|event| matches!(
            event.category,
            Category::SideQuestionStarted | Category::SideQuestionCompleted
        )),
        "the switched branch side question writes no event onto alpha"
    );
    let switched_events = events_of(&harness, SESSION, switched_branch);
    assert!(switched_events.iter().any(|event| {
        event.category == Category::SideQuestionCompleted
            && event.identity.branch_id == switched_branch
    }));
    assert_eq!(transcript_texts(&alpha_events), alpha_before);
    assert_events_schema_valid(&harness, SESSION, BRANCH_ALPHA);
    assert_events_schema_valid(&harness, SESSION, switched_branch);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rpc_side_question_resolves_unique_branch_refuses_ambiguous_and_honours_explicit_branch() {
    let root = temp_root("rpc-branches");
    let provider = Arc::new(RouterProvider::new("main answer", "rpc branch answer"));
    let harness = harness_with(&root, provider.clone());
    let contract = Contract::load();

    let rpc_session = "session:rpc-branch";
    let only_branch = "branch:only";
    let other_branch = "branch:other";
    run_main_turn(
        &harness,
        rpc_session,
        only_branch,
        "turn:unique-main",
        "UNIQUE branch context marker",
    )
    .await;

    let server = harness.server();
    let (server_side, client_side) = tokio::io::duplex(256 * 1024);
    tokio::spawn(async move {
        let _ = pet_rpc::serve_stream(server, server_side).await;
    });
    let mut client = Client::new(client_side);
    let hello = client
        .call(
            "hello",
            json!({
                "protocolVersion": "ipc/1",
                "minProtocolVersion": "ipc/1",
                "clientKind": "test",
                "clientVersion": "1",
                "features": [{"name": "durable-stream", "required": true}],
                "transport": "in-process-duplex",
            }),
        )
        .await;
    assert!(hello.get("error").is_none(), "hello must succeed: {hello}");

    // 1. Omitted branchId with exactly one branch resolves to it.
    let omitted_params = json!({"sessionId": rpc_session, "question": "unique branch question"});
    contract.assert_request(
        "session.sideQuestion",
        omitted_params.clone(),
        "omitted branch",
    );
    let unique = client.call("session.sideQuestion", omitted_params).await;
    contract.assert_frame(&unique, "session.sideQuestion unique branch");
    assert!(unique.get("error").is_none(), "{unique}");
    assert_eq!(unique["result"]["status"], json!("completed"));
    assert_eq!(unique["result"]["cache"]["usedSnapshot"], json!(true));
    assert_eq!(
        unique["result"]["cache"]["sourceTurnId"],
        json!("turn:unique-main")
    );
    let only_events = events_of(&harness, rpc_session, only_branch);
    let only_side_before: Vec<_> = only_events
        .iter()
        .filter(|event| {
            matches!(
                event.category,
                Category::SideQuestionStarted | Category::SideQuestionCompleted
            )
        })
        .collect();
    assert_eq!(only_side_before.len(), 2);
    assert!(only_side_before
        .iter()
        .all(|event| event.identity.branch_id == only_branch));

    // 2. A second branch makes the omitted branch ambiguous: refuse with branch_required.
    run_main_turn(
        &harness,
        rpc_session,
        other_branch,
        "turn:other-main",
        "OTHER branch context marker",
    )
    .await;
    let ambiguous = client
        .call(
            "session.sideQuestion",
            json!({"sessionId": rpc_session, "question": "which branch?"}),
        )
        .await;
    assert_eq!(ambiguous["error"]["code"], json!(-32602), "{ambiguous}");
    assert_eq!(
        ambiguous["error"]["data"]["reason"],
        json!("branch_required")
    );
    let branches: Vec<&str> = ambiguous["error"]["data"]["branches"]
        .as_array()
        .expect("branches listed")
        .iter()
        .filter_map(Value::as_str)
        .collect();
    assert!(branches.contains(&only_branch) && branches.contains(&other_branch));
    assert_eq!(
        events_of(&harness, rpc_session, only_branch)
            .iter()
            .filter(|event| matches!(
                event.category,
                Category::SideQuestionStarted | Category::SideQuestionCompleted
            ))
            .count(),
        2,
        "ambiguous refusal writes no event onto the first branch"
    );
    assert!(
        !events_of(&harness, rpc_session, other_branch)
            .iter()
            .any(|event| matches!(
                event.category,
                Category::SideQuestionStarted | Category::SideQuestionCompleted
            )),
        "ambiguous refusal writes no event onto the second branch"
    );

    // 3. Explicit branchId targets exactly that branch.
    let explicit_params = json!({
        "sessionId": rpc_session,
        "branchId": other_branch,
        "question": "other branch question",
    });
    contract.assert_request(
        "session.sideQuestion",
        explicit_params.clone(),
        "explicit branch",
    );
    let targeted = client.call("session.sideQuestion", explicit_params).await;
    contract.assert_frame(&targeted, "session.sideQuestion explicit branch");
    assert!(targeted.get("error").is_none(), "{targeted}");
    assert_eq!(targeted["result"]["status"], json!("completed"));
    assert_eq!(
        targeted["result"]["cache"]["sourceTurnId"],
        json!("turn:other-main")
    );
    let other_events = events_of(&harness, rpc_session, other_branch);
    assert_eq!(
        other_events
            .iter()
            .filter(|event| matches!(
                event.category,
                Category::SideQuestionStarted | Category::SideQuestionCompleted
            ))
            .count(),
        2
    );
    assert!(other_events.iter().any(|event| {
        event.category == Category::SideQuestionCompleted
            && event.identity.branch_id == other_branch
    }));
    assert_eq!(
        events_of(&harness, rpc_session, only_branch)
            .iter()
            .filter(|event| matches!(
                event.category,
                Category::SideQuestionStarted | Category::SideQuestionCompleted
            ))
            .count(),
        2,
        "the explicit other-branch call does not write onto the first branch"
    );

    let explicit_side = side_requests(&provider)
        .into_iter()
        .find(|request| {
            request
                .messages
                .last()
                .is_some_and(|message| message.text.contains("other branch question"))
        })
        .expect("explicit side request");
    assert!(explicit_side
        .messages
        .iter()
        .any(|message| message.text.contains("OTHER branch context marker")));
    assert!(!explicit_side
        .messages
        .iter()
        .any(|message| message.text.contains("UNIQUE branch context marker")));

    // 4. Invalid branchId and unknown params are invalid_params.
    let bad_branch = client
        .call(
            "session.sideQuestion",
            json!({"sessionId": rpc_session, "branchId": "bad branch", "question": "x"}),
        )
        .await;
    assert_eq!(bad_branch["error"]["code"], json!(-32602), "{bad_branch}");
    assert_eq!(
        bad_branch["error"]["data"]["reason"],
        json!("invalid_branch_id")
    );
    let unknown_param = client
        .call(
            "session.sideQuestion",
            json!({"sessionId": rpc_session, "question": "x", "extra": true}),
        )
        .await;
    assert_eq!(
        unknown_param["error"]["code"],
        json!(-32602),
        "{unknown_param}"
    );

    // 5. A fresh session with no history still answers (default branch fresh build).
    let fresh = client
        .call(
            "session.sideQuestion",
            json!({"sessionId": "session:rpc-fresh", "question": "fresh question"}),
        )
        .await;
    contract.assert_frame(&fresh, "session.sideQuestion fresh session");
    assert!(fresh.get("error").is_none(), "{fresh}");
    assert_eq!(fresh["result"]["status"], json!("completed"));
    assert_eq!(fresh["result"]["cache"]["usedSnapshot"], json!(false));
    let fresh_events = events_of(&harness, "session:rpc-fresh", "branch:main");
    assert!(fresh_events.iter().any(|event| {
        event.category == Category::SideQuestionCompleted
            && event.identity.branch_id == "branch:main"
    }));

    assert_events_schema_valid(&harness, rpc_session, only_branch);
    assert_events_schema_valid(&harness, rpc_session, other_branch);
    assert_events_schema_valid(&harness, "session:rpc-fresh", "branch:main");
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// Independent cancellation: session.sideQuestionCancel
// ---------------------------------------------------------------------------

async fn connect_client(harness: &Arc<Harness>) -> Client {
    let server = harness.server();
    let (server_side, client_side) = tokio::io::duplex(512 * 1024);
    tokio::spawn(async move {
        let _ = pet_rpc::serve_stream(server, server_side).await;
    });
    let mut client = Client::new(client_side);
    let hello = client
        .call(
            "hello",
            json!({
                "protocolVersion": "ipc/1",
                "minProtocolVersion": "ipc/1",
                "clientKind": "test",
                "clientVersion": "1",
                "features": [{"name": "durable-stream", "required": true}],
                "transport": "in-process-duplex",
            }),
        )
        .await;
    assert!(hello.get("error").is_none(), "hello must succeed: {hello}");
    client
}

fn side_started_ids(harness: &Harness, session: &str, branch: &str) -> Vec<String> {
    events_of(harness, session, branch)
        .iter()
        .filter(|event| event.category == Category::SideQuestionStarted)
        .filter_map(|event| {
            event
                .payload
                .get("sideQuestionId")
                .and_then(Value::as_str)
                .map(str::to_string)
        })
        .collect()
}

async fn wait_for_side_started(
    harness: &Arc<Harness>,
    session: &str,
    branch: &str,
    count: usize,
) -> Vec<String> {
    let deadline = tokio::time::Instant::now() + Duration::from_secs(8);
    loop {
        let ids = side_started_ids(harness, session, branch);
        if ids.len() >= count {
            return ids;
        }
        assert!(
            tokio::time::Instant::now() < deadline,
            "side question never started (have {ids:?}, want {count})"
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
}

async fn wait_for_cancelled(provider: &RouterProvider, count: usize) {
    let deadline = tokio::time::Instant::now() + Duration::from_secs(8);
    while provider.cancelled_count() < count {
        assert!(
            tokio::time::Instant::now() < deadline,
            "provider never observed cancellation (have {}, want {count})",
            provider.cancelled_count()
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
}

fn side_request_frames(provider: &RouterProvider) -> Vec<ProviderRequest> {
    provider
        .requests()
        .into_iter()
        .filter(is_side_request)
        .collect()
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rpc_side_question_cancel_is_independent_stateful_and_schema_valid() {
    let root = temp_root("cancel-rpc");
    let gate = Arc::new(tokio::sync::Semaphore::new(0));
    let provider = Arc::new(
        RouterProvider::new("main answer", "side answer")
            .with_question_mode("hold one", SideMode::WaitCancel)
            .with_question_mode("hold three", SideMode::WaitCancel)
            .with_cancel_hold(Arc::clone(&gate)),
    );
    let harness = harness_with(&root, provider.clone());
    run_main_turn(
        &harness,
        SESSION,
        BRANCH,
        "turn:cancel-main",
        "main context",
    )
    .await;
    let contract = Contract::load();
    let mut client = connect_client(&harness).await;

    contract.assert_request(
        "session.sideQuestion",
        json!({
            "sessionId": SESSION,
            "branchId": BRANCH,
            "sideQuestionId": "side:caller-supplied",
            "question": "schema check",
        }),
        "sideQuestion with optional client id",
    );
    contract.assert_request(
        "session.sideQuestionCancel",
        json!({"sessionId": SESSION, "sideQuestionId": "side:one", "branchId": BRANCH}),
        "cancel with branchId",
    );
    contract.assert_request(
        "session.sideQuestionCancel",
        json!({"sessionId": SESSION, "sideQuestionId": "side:one"}),
        "cancel without branchId",
    );

    // Start a held side question; read its server-generated id from the durable started event.
    let hold_one_frame = client
        .send(
            "session.sideQuestion",
            json!({"sessionId": SESSION, "branchId": BRANCH, "question": "hold one"}),
        )
        .await;
    let ids = wait_for_side_started(&harness, SESSION, BRANCH, 1).await;
    let id_one = ids[0].clone();

    // Start a second side question concurrently with a caller-supplied id; it completes on
    // its own while the first is still held.
    let two_frame = client
        .send(
            "session.sideQuestion",
            json!({
                "sessionId": SESSION,
                "branchId": BRANCH,
                "sideQuestionId": "side:client-two",
                "question": "fast two",
            }),
        )
        .await;
    let two = client.read_until(two_frame).await;
    contract.assert_frame(&two, "fast second side question");
    assert!(two.get("error").is_none(), "{two}");
    assert_eq!(two["result"]["status"], json!("completed"));
    assert_eq!(two["result"]["sideQuestionId"], json!("side:client-two"));

    // Cancelling the first one cancels only it.
    let cancel_one = client
        .call(
            "session.sideQuestionCancel",
            json!({"sessionId": SESSION, "sideQuestionId": id_one, "branchId": BRANCH}),
        )
        .await;
    contract.assert_frame(&cancel_one, "first cancel");
    assert!(cancel_one.get("error").is_none(), "{cancel_one}");
    let first_cancel = &cancel_one["result"];
    assert_eq!(first_cancel["kind"], json!("sideQuestionCancel"));
    assert_eq!(first_cancel["sessionId"], json!(SESSION));
    assert_eq!(first_cancel["sideQuestionId"], json!(id_one));
    assert_eq!(first_cancel["branchId"], json!(BRANCH));
    assert_eq!(first_cancel["status"], json!("cancel_requested"));
    assert_eq!(first_cancel["cancelRequested"], json!(true));
    assert_eq!(first_cancel["alreadyRequested"], json!(false));
    wait_for_cancelled(&provider, 1).await;

    // The provider is deliberately parked after observing the token; while it is still
    // active a repeated cancel is honest and idempotent.
    let repeated = client
        .call(
            "session.sideQuestionCancel",
            json!({"sessionId": SESSION, "sideQuestionId": id_one}),
        )
        .await;
    contract.assert_frame(&repeated, "repeated cancel");
    assert_eq!(repeated["result"]["status"], json!("cancel_requested"));
    assert_eq!(repeated["result"]["cancelRequested"], json!(true));
    assert_eq!(repeated["result"]["alreadyRequested"], json!(true));

    // Release the provider; the original ask resolves cancelled with its normal shape.
    gate.add_permits(1);
    let hold_one = client.read_until(hold_one_frame).await;
    contract.assert_frame(&hold_one, "cancelled sideQuestion result");
    assert!(hold_one.get("error").is_none(), "{hold_one}");
    assert_eq!(hold_one["result"]["status"], json!("cancelled"));
    assert_eq!(hold_one["result"]["sideQuestionId"], json!(id_one));
    assert_eq!(hold_one["result"]["error"], json!("cancelled"));
    assert!(hold_one["result"].get("answer").is_none());

    // Late cancel after completion is a truthful business status, not a fake success.
    let late = client
        .call(
            "session.sideQuestionCancel",
            json!({"sessionId": SESSION, "sideQuestionId": id_one, "branchId": BRANCH}),
        )
        .await;
    contract.assert_frame(&late, "late cancel");
    assert!(late.get("error").is_none(), "{late}");
    assert_eq!(late["result"]["status"], json!("already_finished"));
    assert_eq!(late["result"]["cancelRequested"], json!(false));
    assert_eq!(late["result"]["finalStatus"], json!("cancelled"));

    // Unknown id and ownership mismatch do not touch anything.
    let unknown = client
        .call(
            "session.sideQuestionCancel",
            json!({"sessionId": SESSION, "sideQuestionId": "side:unknown-1"}),
        )
        .await;
    contract.assert_frame(&unknown, "unknown cancel");
    assert_eq!(unknown["result"]["status"], json!("not_found"));
    assert_eq!(unknown["result"]["cancelRequested"], json!(false));

    let before_three = side_started_ids(&harness, SESSION, BRANCH).len();
    let hold_three_frame = client
        .send(
            "session.sideQuestion",
            json!({"sessionId": SESSION, "branchId": BRANCH, "question": "hold three"}),
        )
        .await;
    let ids = wait_for_side_started(&harness, SESSION, BRANCH, before_three + 1).await;
    let id_three = ids.last().expect("new side question id").clone();
    assert_ne!(id_three, id_one);
    for (label, params) in [
        (
            "wrong session",
            json!({"sessionId": "session:someone-else", "sideQuestionId": id_three, "branchId": BRANCH}),
        ),
        (
            "wrong branch",
            json!({"sessionId": SESSION, "sideQuestionId": id_three, "branchId": "branch:elsewhere"}),
        ),
    ] {
        let refused = client.call("session.sideQuestionCancel", params).await;
        assert_eq!(
            refused["error"]["code"],
            json!(-32602),
            "{label}: {refused}"
        );
        assert_eq!(
            refused["error"]["data"]["reason"],
            json!("side_question_mismatch"),
            "{label}: {refused}"
        );
    }
    // The ownership refusals above did not cancel the active request; late cancel for the
    // older id still cannot hit the new one either.
    let still_late = client
        .call(
            "session.sideQuestionCancel",
            json!({"sessionId": SESSION, "sideQuestionId": id_one}),
        )
        .await;
    assert_eq!(still_late["result"]["status"], json!("already_finished"));
    assert_eq!(
        provider.cancelled_count(),
        1,
        "late cancel must not hit the new side question"
    );

    let cancel_three = client
        .call(
            "session.sideQuestionCancel",
            json!({"sessionId": SESSION, "sideQuestionId": id_three, "branchId": BRANCH}),
        )
        .await;
    assert_eq!(cancel_three["result"]["status"], json!("cancel_requested"));
    wait_for_cancelled(&provider, 2).await;
    gate.add_permits(1);
    let hold_three = client.read_until(hold_three_frame).await;
    assert_eq!(hold_three["result"]["status"], json!("cancelled"));
    assert_eq!(hold_three["result"]["sideQuestionId"], json!(id_three));

    // Caller-supplied ids cannot be reused while retained in the finished ledger.
    let conflict = client
        .call(
            "session.sideQuestion",
            json!({
                "sessionId": SESSION,
                "branchId": BRANCH,
                "sideQuestionId": "side:client-two",
                "question": "reuse id",
            }),
        )
        .await;
    assert_eq!(conflict["error"]["code"], json!(-32602), "{conflict}");
    assert_eq!(
        conflict["error"]["data"]["reason"],
        json!("side_question_conflict")
    );

    // Malformed cancel requests are structured invalid_params.
    for (label, params, reason) in [
        (
            "bad session",
            json!({"sessionId": "not-namespaced", "sideQuestionId": "side:one"}),
            Some("invalid_session_id"),
        ),
        (
            "bad side id",
            json!({"sessionId": SESSION, "sideQuestionId": "not-namespaced"}),
            Some("invalid_side_question_id"),
        ),
        (
            "bad branch",
            json!({"sessionId": SESSION, "sideQuestionId": "side:one", "branchId": "bad branch"}),
            Some("invalid_branch_id"),
        ),
        (
            "extra field",
            json!({"sessionId": SESSION, "sideQuestionId": "side:one", "extra": 1}),
            None,
        ),
    ] {
        let bad = client.call("session.sideQuestionCancel", params).await;
        assert_eq!(bad["error"]["code"], json!(-32602), "{label}: {bad}");
        if let Some(reason) = reason {
            assert_eq!(
                bad["error"]["data"]["reason"],
                json!(reason),
                "{label}: {bad}"
            );
        }
    }

    let events = events_of(&harness, SESSION, BRANCH);
    let cancelled_events: Vec<_> = events
        .iter()
        .filter(|event| event.category == Category::SideQuestionCancelled)
        .collect();
    assert_eq!(cancelled_events.len(), 2);
    for event in &cancelled_events {
        assert_eq!(event.identity.session_id, SESSION);
        assert_eq!(event.identity.branch_id, BRANCH);
        assert_eq!(event.payload["status"], json!("cancelled"));
        assert_eq!(event.payload["error"], json!("cancelled"));
    }
    assert!(side_request_frames(&provider).len() >= 3);
    assert_events_schema_valid(&harness, SESSION, BRANCH);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn rpc_side_question_cancel_leaves_the_main_turn_running() {
    let root = temp_root("cancel-main");
    let provider = Arc::new(
        RouterProvider::new("main continues", "side answer")
            .with_main_delay(1500)
            .with_side_mode(SideMode::WaitCancel),
    );
    let harness = harness_with(&root, provider.clone());
    let identity = main_identity(SESSION, BRANCH, "turn:main-cancel-side");
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    let main_harness = Arc::clone(&harness);
    let main_task = tokio::spawn(async move {
        main_harness
            .run_once(
                identity,
                "submission:main-cancel-side",
                &json!({"text": "slow main"}),
                control,
            )
            .await
    });
    let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
    while provider.requests().is_empty() {
        assert!(tokio::time::Instant::now() < deadline, "main never started");
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    let mut client = connect_client(&harness).await;
    let frame = client
        .send(
            "session.sideQuestion",
            json!({"sessionId": SESSION, "branchId": BRANCH, "question": "cancel me while main runs"}),
        )
        .await;
    let ids = wait_for_side_started(&harness, SESSION, BRANCH, 1).await;
    let cancel = client
        .call(
            "session.sideQuestionCancel",
            json!({"sessionId": SESSION, "sideQuestionId": ids[0], "branchId": BRANCH}),
        )
        .await;
    assert_eq!(cancel["result"]["status"], json!("cancel_requested"));
    let side = client.read_until(frame).await;
    assert_eq!(side["result"]["status"], json!("cancelled"));
    assert!(
        !main_task.is_finished(),
        "cancelling a side question must not stop the running main turn"
    );
    let report = main_task
        .await
        .expect("main task joins")
        .expect("main turn succeeds");
    assert_eq!(report.answer, "main continues");
    assert_events_schema_valid(&harness, SESSION, BRANCH);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn closing_the_connection_cancels_only_its_active_side_question() {
    let root = temp_root("cancel-close");
    let provider = Arc::new(
        RouterProvider::new("main continues", "side answer")
            .with_main_delay(900)
            .with_side_mode(SideMode::WaitCancel),
    );
    let harness = harness_with(&root, provider.clone());
    let identity = main_identity(SESSION, BRANCH, "turn:close-main");
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    let main_harness = Arc::clone(&harness);
    let main_task = tokio::spawn(async move {
        main_harness
            .run_once(
                identity,
                "submission:close-main",
                &json!({"text": "main during close"}),
                control,
            )
            .await
    });
    let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
    while provider.requests().is_empty() {
        assert!(tokio::time::Instant::now() < deadline, "main never started");
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    let mut client = connect_client(&harness).await;
    let _frame = client
        .send(
            "session.sideQuestion",
            json!({"sessionId": SESSION, "branchId": BRANCH, "question": "close cancels me"}),
        )
        .await;
    let ids = wait_for_side_started(&harness, SESSION, BRANCH, 1).await;
    let id = ids[0].clone();
    drop(client);
    wait_for_cancelled(&provider, 1).await;
    let deadline = tokio::time::Instant::now() + Duration::from_secs(8);
    loop {
        let events = events_of(&harness, SESSION, BRANCH);
        if events.iter().any(|event| {
            event.category == Category::SideQuestionCancelled
                && event.payload["sideQuestionId"] == json!(id)
        }) {
            break;
        }
        assert!(
            tokio::time::Instant::now() < deadline,
            "closing the connection never cancelled its side question"
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    // The closed connection's side question is finished in the registry, while the main
    // turn keeps running to completion.
    let mut fresh = connect_client(&harness).await;
    let late = fresh
        .call(
            "session.sideQuestionCancel",
            json!({"sessionId": SESSION, "sideQuestionId": id}),
        )
        .await;
    assert_eq!(late["result"]["status"], json!("already_finished"));
    assert_eq!(late["result"]["finalStatus"], json!("cancelled"));
    let report = main_task
        .await
        .expect("main task joins")
        .expect("main turn succeeds");
    assert_eq!(report.answer, "main continues");
    assert_events_schema_valid(&harness, SESSION, BRANCH);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn restart_forgets_in_flight_side_question_registrations() {
    let root = temp_root("cancel-restart");
    let provider = Arc::new(RouterProvider::new("main answer", "first side answer"));
    let harness = harness_with(&root, provider);
    let mut client = connect_client(&harness).await;
    let first = client
        .call(
            "session.sideQuestion",
            json!({"sessionId": SESSION, "branchId": BRANCH, "question": "before restart"}),
        )
        .await;
    assert_eq!(first["result"]["status"], json!("completed"));
    let old_id = first["result"]["sideQuestionId"]
        .as_str()
        .unwrap()
        .to_string();

    // A fresh harness process has an empty in-memory registry: the old id is not found and
    // cannot hit any new request.
    let root2 = temp_root("cancel-restart-2");
    let provider2 = Arc::new(RouterProvider::new("main answer", "second side answer"));
    let harness2 = harness_with(&root2, provider2);
    let mut fresh = connect_client(&harness2).await;
    let late = fresh
        .call(
            "session.sideQuestionCancel",
            json!({"sessionId": SESSION, "sideQuestionId": old_id}),
        )
        .await;
    assert_eq!(late["result"]["status"], json!("not_found"));
    assert_eq!(late["result"]["cancelRequested"], json!(false));
    let new_ask = fresh
        .call(
            "session.sideQuestion",
            json!({"sessionId": SESSION, "branchId": BRANCH, "question": "after restart"}),
        )
        .await;
    assert_eq!(new_ask["result"]["status"], json!("completed"));
    assert_ne!(new_ask["result"]["sideQuestionId"], json!(old_id));
    let _ = std::fs::remove_dir_all(&root);
    let _ = std::fs::remove_dir_all(&root2);
}

async fn wait_for_side_request_marker(provider: &RouterProvider, marker: &str) {
    let deadline = tokio::time::Instant::now() + Duration::from_secs(8);
    loop {
        let seen = provider.requests().iter().any(|request| {
            is_side_request(request)
                && request
                    .messages
                    .last()
                    .is_some_and(|message| message.text.contains(marker))
        });
        if seen {
            return;
        }
        assert!(
            tokio::time::Instant::now() < deadline,
            "side request with marker {marker:?} never reached the provider"
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
}

/// One armed failpoint seam that is always released on drop, including on assertion failure.
struct Seam {
    inner: pet_kernel::failpoint::Seam,
}

impl Seam {
    fn arm(name: &str) -> Seam {
        Seam {
            inner: pet_kernel::failpoint::arm(name),
        }
    }

    fn wait_hit(&self, what: &str) {
        assert!(
            self.inner.wait_hit(Duration::from_secs(5)),
            "failpoint seam was never reached: {what}"
        );
    }

    fn release(&self) {
        self.inner.release();
    }
}

impl Drop for Seam {
    fn drop(&mut self) {
        self.inner.release();
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn forked_branch_without_events_resolves_from_current_history_head_and_uses_fresh_context() {
    let root = temp_root("fork-head");
    let provider = Arc::new(RouterProvider::new("main answer", "fork head side answer"));
    let harness = harness_with(&root, provider.clone());
    let fork_session = "session:fork-head";
    let parent_branch = "branch:fork-parent";
    let forked_branch = "branch:fork-child";
    run_main_turn(
        &harness,
        fork_session,
        parent_branch,
        "turn:fork-1",
        "FORK_PARENT_FIRST marker",
    )
    .await;
    run_main_turn(
        &harness,
        fork_session,
        parent_branch,
        "turn:fork-2",
        "FORK_PARENT_SECOND marker",
    )
    .await;
    let anchor = events_of(&harness, fork_session, parent_branch)
        .into_iter()
        .find(|event| {
            event.category == Category::UserIntent
                && event.identity.turn_id.as_deref() == Some("turn:fork-2")
        })
        .expect("second turn user intent exists");
    assert!(
        anchor.sequence >= 2,
        "the anchor needs a record in front of it"
    );
    let fork_identity = main_identity(fork_session, parent_branch, "turn:fork-2");
    harness
        .store()
        .record_branch_fork(BranchForkRequest::recall(
            &fork_identity,
            "event:fork-head-declaration",
            forked_branch,
            "turn:fork-2",
            anchor.event_id.clone(),
        ))
        .expect("fork declaration is recorded in the parent branch");
    assert_eq!(
        harness
            .store()
            .current_history_head(&fork_identity)
            .expect("history head"),
        Some(forked_branch.to_string()),
        "the current history head is the forked branch even before it has local events"
    );
    let parent_events_before_side = events_of(&harness, fork_session, parent_branch).len();

    let result = harness
        .ask_side_question(
            fork_session,
            None,
            "which branch is current",
            CancelToken::new(),
        )
        .await
        .expect("side question on the resolved head");
    assert_eq!(result.status, "completed");
    assert_eq!(result.answer.as_deref(), Some("fork head side answer"));
    assert!(
        !result.cache.used_snapshot,
        "the forked head has no snapshot of its own"
    );
    assert_eq!(result.cache.source_turn_id, None);

    let side_request = side_requests(&provider)
        .into_iter()
        .find(|request| {
            request
                .messages
                .last()
                .is_some_and(|message| message.text.contains("which branch is current"))
        })
        .expect("side request");
    assert!(
        !side_request.messages.iter().any(|message| {
            message.text.contains("FORK_PARENT_FIRST marker")
                || message.text.contains("FORK_PARENT_SECOND marker")
        }),
        "the parent snapshot must not leak into the forked head"
    );
    let child_events = events_of(&harness, fork_session, forked_branch);
    assert!(child_events.iter().any(|event| {
        event.category == Category::SideQuestionStarted && event.identity.branch_id == forked_branch
    }));
    assert!(child_events.iter().any(|event| {
        event.category == Category::SideQuestionCompleted
            && event.identity.branch_id == forked_branch
    }));
    assert_eq!(
        events_of(&harness, fork_session, parent_branch).len(),
        parent_events_before_side,
        "no side-question event may be written to the parent branch"
    );

    // Once the forked head has local events, the resolver still settles on that same head.
    let second = harness
        .ask_side_question(fork_session, None, "second on head", CancelToken::new())
        .await
        .expect("second side question on the resolved head");
    assert_eq!(second.status, "completed");
    assert_events_schema_valid(&harness, fork_session, forked_branch);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn snapshot_cache_keeps_only_a_bounded_recent_set_per_session() {
    let root = temp_root("snapshot-lru");
    let provider = Arc::new(RouterProvider::new("main answer", "lru side answer"));
    let harness = harness_with(&root, provider.clone());
    let lru_session = "session:lru";
    for index in 0..5 {
        let branch = format!("branch:lru-{index}");
        let turn = format!("turn:lru-{index}");
        let text = format!("LRU_BRANCH_{index}_MARKER context");
        run_main_turn(&harness, lru_session, &branch, &turn, &text).await;
    }

    let oldest = harness
        .ask_side_question(
            lru_session,
            Some("branch:lru-0"),
            "oldest branch question",
            CancelToken::new(),
        )
        .await
        .expect("oldest side question");
    assert_eq!(oldest.status, "completed");
    assert!(
        !oldest.cache.used_snapshot,
        "the oldest branch snapshot must be evicted, not reused"
    );
    assert_eq!(oldest.cache.source_turn_id, None);
    let oldest_request = side_requests(&provider)
        .into_iter()
        .find(|request| {
            request
                .messages
                .last()
                .is_some_and(|message| message.text.contains("oldest branch question"))
        })
        .expect("oldest side request");
    assert!(
        !oldest_request
            .messages
            .iter()
            .any(|message| message.text.contains("LRU_BRANCH_0_MARKER")),
        "evicted branch context must not leak into the fresh build"
    );

    let newest = harness
        .ask_side_question(
            lru_session,
            Some("branch:lru-4"),
            "newest branch question",
            CancelToken::new(),
        )
        .await
        .expect("newest side question");
    assert_eq!(newest.status, "completed");
    assert!(
        newest.cache.used_snapshot,
        "the newest branch snapshot is still cached"
    );
    assert_eq!(newest.cache.source_turn_id.as_deref(), Some("turn:lru-4"));
    let newest_request = side_requests(&provider)
        .into_iter()
        .find(|request| {
            request
                .messages
                .last()
                .is_some_and(|message| message.text.contains("newest branch question"))
        })
        .expect("newest side request");
    assert!(newest_request
        .messages
        .iter()
        .any(|message| message.text.contains("LRU_BRANCH_4_MARKER")));
    assert_events_schema_valid(&harness, lru_session, "branch:lru-4");
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn short_namespaced_side_question_id_runs_without_panic_and_cleans_up() {
    let root = temp_root("short-id");
    let provider = Arc::new(
        RouterProvider::new("main answer", "short id answer")
            .with_question_mode("short wait", SideMode::WaitCancel),
    );
    let harness = harness_with(&root, provider.clone());

    let start = harness
        .begin_side_question(SESSION, Some(BRANCH), "short id question", Some("ab:c"))
        .expect("short namespaced id is valid");
    let outcome = tokio::spawn(start.run)
        .await
        .expect("the side question task must not panic");
    let value = outcome.expect("side question succeeds");
    assert_eq!(value["kind"], json!("sideQuestion"));
    assert_eq!(value["sideQuestionId"], json!("ab:c"));
    assert_eq!(value["status"], json!("completed"));
    assert_eq!(value["answer"], json!("short id answer"));

    let request_ids: Vec<String> = side_requests(&provider)
        .into_iter()
        .map(|request| request.request_id)
        .collect();
    assert_eq!(request_ids.len(), 1);
    assert!(
        pet_kernel::is_namespaced_id(&request_ids[0]),
        "derived request id must be a valid namespaced id: {}",
        request_ids[0]
    );

    let late = harness
        .cancel_side_question(SESSION, "ab:c", Some(BRANCH))
        .expect("late cancel");
    assert_eq!(late.status, "already_finished");
    assert_eq!(late.final_status.as_deref(), Some("completed"));

    let conflict = harness
        .begin_side_question(SESSION, Some(BRANCH), "again", Some("ab:c"))
        .err()
        .expect("a finished short id cannot be reused");
    assert_eq!(conflict.code, pet_rpc::RpcCode::InvalidParams);
    assert_eq!(
        conflict
            .data
            .as_ref()
            .and_then(|data| data.get("reason"))
            .and_then(Value::as_str),
        Some("side_question_conflict")
    );

    let second = harness
        .begin_side_question(SESSION, Some(BRANCH), "short d question", Some("ab:d"))
        .expect("second short id");
    let second_outcome = tokio::spawn(second.run)
        .await
        .expect("second short id must not panic")
        .expect("second short id succeeds");
    assert_eq!(second_outcome["sideQuestionId"], json!("ab:d"));
    let side_ids: Vec<String> = side_requests(&provider)
        .into_iter()
        .map(|request| request.request_id)
        .collect();
    assert_eq!(side_ids.len(), 2);
    assert_eq!(side_ids[0], request_ids[0]);
    assert_ne!(side_ids[0], side_ids[1]);
    assert!(pet_kernel::is_namespaced_id(&side_ids[1]));

    // A short id can also be cancelled while active.
    let active = harness
        .begin_side_question(SESSION, Some(BRANCH), "short wait", Some("ab:e"))
        .expect("third short id");
    let active_task = tokio::spawn(active.run);
    wait_for_side_started(&harness, SESSION, BRANCH, 3).await;
    let cancel = harness
        .cancel_side_question(SESSION, "ab:e", None)
        .expect("cancel active short id");
    assert_eq!(cancel.status, "cancel_requested");
    assert!(cancel.cancel_requested);
    let cancelled = active_task
        .await
        .expect("active short id must not panic")
        .expect("cancelled result");
    assert_eq!(cancelled["sideQuestionId"], json!("ab:e"));
    assert_eq!(cancelled["status"], json!("cancelled"));
    assert_events_schema_valid(&harness, SESSION, BRANCH);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_panicking_side_question_run_persists_failed_and_settles_once() {
    let root = temp_root("panic-cleanup");
    let provider =
        Arc::new(RouterProvider::new("main answer", "unused").with_side_mode(SideMode::Panic));
    let harness = harness_with(&root, provider);
    let start = harness
        .begin_side_question(
            SESSION,
            Some(BRANCH),
            "panic please",
            Some("side:will-panic"),
        )
        .expect("begin");
    let outcome = tokio::spawn(start.run)
        .await
        .expect("the provider panic must be caught, not abort the task")
        .expect("a panicking provider still returns a structured result");
    assert_eq!(outcome["status"], json!("failed"));
    assert_eq!(outcome["sideQuestionId"], json!("side:will-panic"));
    assert!(outcome["error"]
        .as_str()
        .is_some_and(|error| error.contains("panic")));

    let events = events_of(&harness, SESSION, BRANCH);
    let failed: Vec<_> = events
        .iter()
        .filter(|event| {
            event.category == Category::SideQuestionFailed
                && event.payload["sideQuestionId"] == json!("side:will-panic")
        })
        .collect();
    assert_eq!(failed.len(), 1, "a panic persists exactly one failed event");
    assert!(!events.iter().any(|event| {
        event.category == Category::SideQuestionCompleted
            && event.payload["sideQuestionId"] == json!("side:will-panic")
    }));
    assert_events_schema_valid(&harness, SESSION, BRANCH);

    let cancel = harness
        .cancel_side_question(SESSION, "side:will-panic", Some(BRANCH))
        .expect("cancel after panic");
    assert_eq!(
        cancel.status, "already_finished",
        "a panicking run must not leave its active registration behind"
    );
    assert_eq!(cancel.final_status.as_deref(), Some("failed"));
    // Registration capacity was released exactly once: the next request fits.
    let next = harness
        .begin_side_question(
            SESSION,
            Some(BRANCH),
            "after panic",
            Some("side:after-panic"),
        )
        .expect("capacity released after panic");
    drop(next);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn a_panicking_side_question_over_rpc_returns_a_structured_failed_result() {
    let root = temp_root("panic-rpc");
    let provider =
        Arc::new(RouterProvider::new("main answer", "unused").with_side_mode(SideMode::Panic));
    let harness = harness_with(&root, provider);
    let contract = Contract::load();
    let mut client = connect_client(&harness).await;
    let frame = client
        .send(
            "session.sideQuestion",
            json!({
                "sessionId": SESSION,
                "branchId": BRANCH,
                "sideQuestionId": "side:panic-rpc",
                "question": "panic over rpc",
            }),
        )
        .await;
    let response = client
        .read_until_timeout(frame, Duration::from_secs(3))
        .await
        .expect("a panicking provider still answers the RPC with a structured result");
    contract.assert_frame(&response, "panicking sideQuestion response");
    assert!(response.get("error").is_none(), "{response}");
    assert_eq!(response["result"]["status"], json!("failed"));
    assert_eq!(
        response["result"]["sideQuestionId"],
        json!("side:panic-rpc")
    );
    assert_eq!(response["result"]["kind"], json!("sideQuestion"));
    let cancel = client
        .call(
            "session.sideQuestionCancel",
            json!({"sessionId": SESSION, "sideQuestionId": "side:panic-rpc", "branchId": BRANCH}),
        )
        .await;
    assert_eq!(cancel["result"]["status"], json!("already_finished"));
    assert_eq!(cancel["result"]["finalStatus"], json!("failed"));
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn cancel_after_finalization_is_refused_while_publication_gate_holds_the_final_event() {
    let root = temp_root("finalize-gate");
    let answer_gate = Arc::new(tokio::sync::Semaphore::new(0));
    let provider = Arc::new(
        RouterProvider::new("main answer", "finalized answer")
            .with_question_mode("finalize gated", SideMode::HoldAnswer)
            .with_answer_hold(Arc::clone(&answer_gate)),
    );
    let harness = harness_with(&root, provider.clone());
    let contract = Contract::load();
    let mut client = connect_client(&harness).await;
    let side_frame = client
        .send(
            "session.sideQuestion",
            json!({
                "sessionId": SESSION,
                "branchId": BRANCH,
                "sideQuestionId": "side:gate-1",
                "question": "finalize gated",
            }),
        )
        .await;
    wait_for_side_request_marker(&provider, "finalize gated").await;
    assert!(events_of(&harness, SESSION, BRANCH).iter().any(|event| {
        event.category == Category::SideQuestionStarted
            && event.payload["sideQuestionId"] == json!("side:gate-1")
    }));

    // Another thread holds the branch publication gate, so the final event cannot publish.
    let store = harness.store().clone();
    let (held_tx, held_rx) = std::sync::mpsc::channel();
    let (release_tx, release_rx) = std::sync::mpsc::channel();
    let holder = std::thread::spawn(move || {
        store
            .with_branch_publish_lock(
                SESSION,
                BRANCH,
                |_gate| -> Result<(), pet_store::StoreError> {
                    let _ = held_tx.send(());
                    let _ = release_rx.recv();
                    Ok(())
                },
            )
            .expect("holder releases gate");
    });
    held_rx
        .recv_timeout(Duration::from_secs(10))
        .expect("another thread acquired the publication gate");

    let seam = Seam::arm("side_question.after_finalize_decision");
    answer_gate.add_permits(1);
    seam.wait_hit(
        "the side question decided its terminal status before publishing the final event",
    );

    // Finalized but not yet published: cancel reports the decided terminal status and must not
    // claim cancel_requested.
    let cancel = client
        .call(
            "session.sideQuestionCancel",
            json!({"sessionId": SESSION, "sideQuestionId": "side:gate-1", "branchId": BRANCH}),
        )
        .await;
    contract.assert_frame(&cancel, "cancel while finalizing");
    assert!(cancel.get("error").is_none(), "{cancel}");
    assert_eq!(
        cancel["result"]["status"],
        json!("already_finished"),
        "{cancel}"
    );
    assert_eq!(cancel["result"]["cancelRequested"], json!(false));
    assert_eq!(cancel["result"]["alreadyRequested"], json!(false));
    assert_eq!(cancel["result"]["finalStatus"], json!("completed"));

    seam.release();
    release_tx
        .send(())
        .expect("release the held publication gate");
    holder.join().expect("holder thread joins");

    let side = client.read_until(side_frame).await;
    contract.assert_frame(&side, "finalized side question result");
    assert!(side.get("error").is_none(), "{side}");
    assert_eq!(side["result"]["status"], json!("completed"));
    assert_eq!(side["result"]["answer"], json!("finalized answer"));

    let events = events_of(&harness, SESSION, BRANCH);
    assert_eq!(
        events
            .iter()
            .filter(|event| event.category == Category::SideQuestionCompleted)
            .count(),
        1
    );
    assert!(!events
        .iter()
        .any(|event| event.category == Category::SideQuestionCancelled));
    let late = client
        .call(
            "session.sideQuestionCancel",
            json!({"sessionId": SESSION, "sideQuestionId": "side:gate-1"}),
        )
        .await;
    assert_eq!(late["result"]["status"], json!("already_finished"));
    assert_eq!(late["result"]["finalStatus"], json!("completed"));
    assert_events_schema_valid(&harness, SESSION, BRANCH);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn closing_a_connection_never_cancels_a_reused_visible_id_on_another_connection() {
    let root = temp_root("reuse-id-close");
    let cancel_gate = Arc::new(tokio::sync::Semaphore::new(0));
    let provider = Arc::new(
        RouterProvider::new("main answer", "side answer")
            .with_question_mode("reuse second hold", SideMode::WaitCancel)
            .with_cancel_hold(Arc::clone(&cancel_gate)),
    );
    let harness = harness_with(&root, provider.clone());
    let other_branch = "branch:reuse-other";
    run_main_turn(
        &harness,
        SESSION,
        other_branch,
        "turn:reuse-other-main",
        "other branch context",
    )
    .await;
    run_main_turn(
        &harness,
        SESSION,
        BRANCH,
        "turn:reuse-main",
        "main branch context",
    )
    .await;
    let mut first_connection = connect_client(&harness).await;
    let first = first_connection
        .call(
            "session.sideQuestion",
            json!({
                "sessionId": SESSION,
                "branchId": BRANCH,
                "sideQuestionId": "side:reuse-x",
                "question": "reuse first",
            }),
        )
        .await;
    assert_eq!(first["result"]["status"], json!("completed"), "{first}");

    // Evict the finished id from the bounded ledger; the same id may be reused on a
    // different branch scope (same-scope reuse stays refused by persistent events).
    for _ in 0..256 {
        let filler = harness
            .ask_side_question(SESSION, Some(BRANCH), "filler question", CancelToken::new())
            .await
            .expect("filler side question");
        assert_eq!(filler.status, "completed");
    }
    let same_scope = harness
        .begin_side_question(
            SESSION,
            Some(BRANCH),
            "reuse same scope",
            Some("side:reuse-x"),
        )
        .err()
        .expect("same-scope reuse remains refused after ledger eviction");
    assert_eq!(
        same_scope
            .data
            .as_ref()
            .and_then(|data| data.get("reason"))
            .and_then(Value::as_str),
        Some("side_question_conflict")
    );

    let mut second_connection = connect_client(&harness).await;
    let second_frame = second_connection
        .send(
            "session.sideQuestion",
            json!({
                "sessionId": SESSION,
                "branchId": other_branch,
                "sideQuestionId": "side:reuse-x",
                "question": "reuse second hold",
            }),
        )
        .await;
    wait_for_side_request_marker(&provider, "reuse second hold").await;

    // Connection A finished its old registration; closing it must not touch connection B's new
    // registration even though the visible id is the same.
    drop(first_connection);
    tokio::time::sleep(Duration::from_millis(300)).await;
    assert_eq!(
        provider.cancelled_count(),
        0,
        "closing the old connection cancelled the reused visible id"
    );

    let cancel = second_connection
        .call(
            "session.sideQuestionCancel",
            json!({"sessionId": SESSION, "sideQuestionId": "side:reuse-x", "branchId": other_branch}),
        )
        .await;
    assert!(cancel.get("error").is_none(), "{cancel}");
    assert_eq!(cancel["result"]["status"], json!("cancel_requested"));
    assert_eq!(cancel["result"]["cancelRequested"], json!(true));
    assert_eq!(
        cancel["result"]["alreadyRequested"],
        json!(false),
        "the new registration's token was already cancelled by the old connection"
    );
    wait_for_cancelled(&provider, 1).await;
    cancel_gate.add_permits(1);
    let second = second_connection.read_until(second_frame).await;
    assert_eq!(second["result"]["status"], json!("cancelled"));
    assert_eq!(second["result"]["sideQuestionId"], json!("side:reuse-x"));
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn connection_side_question_limit_backpressures_and_releases_slots() {
    let root = temp_root("conn-limit");
    let provider = Arc::new(
        RouterProvider::new("main continues", "side answer")
            .with_main_delay(700)
            .with_question_mode("hold one", SideMode::WaitCancel)
            .with_question_mode("hold two", SideMode::WaitCancel)
            .with_question_mode("hold three", SideMode::WaitCancel)
            .with_question_mode("hold four", SideMode::WaitCancel),
    );
    let harness = harness_with(&root, provider.clone());
    let identity = main_identity(SESSION, BRANCH, "turn:limit-main");
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    let main_harness = Arc::clone(&harness);
    let main_task = tokio::spawn(async move {
        main_harness
            .run_once(
                identity,
                "submission:limit-main",
                &json!({"text": "slow main"}),
                control,
            )
            .await
    });
    let deadline = tokio::time::Instant::now() + Duration::from_secs(5);
    while provider.requests().is_empty() {
        assert!(tokio::time::Instant::now() < deadline, "main never started");
        tokio::time::sleep(Duration::from_millis(10)).await;
    }

    let contract = Contract::load();
    let mut client = connect_client(&harness).await;
    let held_questions = [
        ("hold one", "side:conn-1"),
        ("hold two", "side:conn-2"),
        ("hold three", "side:conn-3"),
        ("hold four", "side:conn-4"),
    ];
    let mut held_frames = Vec::new();
    for (question, id) in held_questions {
        let frame = client
            .send(
                "session.sideQuestion",
                json!({
                    "sessionId": SESSION,
                    "branchId": BRANCH,
                    "sideQuestionId": id,
                    "question": question,
                }),
            )
            .await;
        held_frames.push(frame);
    }
    wait_for_side_started(&harness, SESSION, BRANCH, 4).await;

    let rejected_id = client
        .send(
            "session.sideQuestion",
            json!({"sessionId": SESSION, "branchId": BRANCH, "question": "over the connection limit"}),
        )
        .await;
    let rejected = client
        .read_until_timeout(rejected_id, Duration::from_secs(2))
        .await
        .expect("per-connection limit must answer immediately with backpressure");
    contract.assert_frame(&rejected, "connection backpressure error");
    assert_eq!(rejected["error"]["code"], json!(-32020), "{rejected}");
    assert_eq!(
        rejected["error"]["errorName"],
        json!("backpressure"),
        "{rejected}"
    );
    assert_eq!(
        rejected["error"]["data"]["reason"],
        json!("side_question_backpressure"),
        "{rejected}"
    );
    assert_eq!(
        rejected["error"]["data"]["scope"],
        json!("connection"),
        "{rejected}"
    );
    assert_eq!(rejected["error"]["data"]["limit"], json!(4), "{rejected}");
    assert_eq!(
        rejected["error"]["data"]["limit"],
        json!(pet_rpc::server::MAX_SIDE_QUESTIONS_PER_CONNECTION),
        "{rejected}"
    );
    assert_eq!(
        side_started_ids(&harness, SESSION, BRANCH).len(),
        4,
        "a backpressured request never registers or starts"
    );

    // Cancelling one held side question frees its slot once the task finishes.
    let cancel = client
        .call(
            "session.sideQuestionCancel",
            json!({"sessionId": SESSION, "sideQuestionId": "side:conn-1", "branchId": BRANCH}),
        )
        .await;
    assert_eq!(
        cancel["result"]["status"],
        json!("cancel_requested"),
        "{cancel}"
    );
    let cancelled = client.read_until(held_frames[0]).await;
    assert_eq!(
        cancelled["result"]["status"],
        json!("cancelled"),
        "{cancelled}"
    );

    let after_cancel = client
        .call(
            "session.sideQuestion",
            json!({
                "sessionId": SESSION,
                "branchId": BRANCH,
                "sideQuestionId": "side:conn-5",
                "question": "fast after cancel",
            }),
        )
        .await;
    contract.assert_frame(
        &after_cancel,
        "side question after cancel releases capacity",
    );
    assert!(after_cancel.get("error").is_none(), "{after_cancel}");
    assert_eq!(after_cancel["result"]["status"], json!("completed"));

    // Completed side questions remove their bindings: more than the per-connection limit of
    // sequential completed requests still succeed on the same connection.
    for index in 0..6 {
        let question = format!("sequential {index}");
        let response = client
            .call(
                "session.sideQuestion",
                json!({"sessionId": SESSION, "branchId": BRANCH, "question": question}),
            )
            .await;
        assert!(
            response.get("error").is_none(),
            "sequential {index}: {response}"
        );
        assert_eq!(
            response["result"]["status"],
            json!("completed"),
            "sequential {index}: {response}"
        );
    }

    // The main turn is unaffected by side-question concurrency and backpressure.
    let report = main_task
        .await
        .expect("main task joins")
        .expect("main turn succeeds");
    assert_eq!(report.answer, "main continues");

    for (offset, id) in ["side:conn-2", "side:conn-3", "side:conn-4"]
        .iter()
        .enumerate()
    {
        let cancel = client
            .call(
                "session.sideQuestionCancel",
                json!({"sessionId": SESSION, "sideQuestionId": id, "branchId": BRANCH}),
            )
            .await;
        assert_eq!(
            cancel["result"]["status"],
            json!("cancel_requested"),
            "{cancel}"
        );
        let response = client.read_until(held_frames[offset + 1]).await;
        assert_eq!(response["result"]["status"], json!("cancelled"));
    }
    assert_events_schema_valid(&harness, SESSION, BRANCH);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 8)]
async fn global_side_question_limit_backpressures_and_releases_capacity() {
    let root = temp_root("global-limit");
    let markers = [
        "global hold one",
        "global hold two",
        "global hold three",
        "global hold four",
        "global hold five",
        "global hold six",
        "global hold seven",
        "global hold eight",
    ];
    let mut provider_builder = RouterProvider::new("main answer", "side answer");
    for marker in markers {
        provider_builder = provider_builder.with_question_mode(marker, SideMode::WaitCancel);
    }
    let provider = Arc::new(provider_builder);
    let harness = harness_with(&root, provider.clone());
    let contract = Contract::load();
    let mut first = connect_client(&harness).await;
    let mut second = connect_client(&harness).await;
    let mut third = connect_client(&harness).await;

    let mut held_frames = Vec::new();
    for (index, marker) in markers.iter().enumerate().take(4) {
        let frame = first
            .send(
                "session.sideQuestion",
                json!({
                    "sessionId": SESSION,
                    "branchId": BRANCH,
                    "sideQuestionId": format!("side:g-a-{index}"),
                    "question": marker,
                }),
            )
            .await;
        held_frames.push((index, frame));
    }
    for (index, marker) in markers.iter().enumerate().skip(4) {
        let frame = second
            .send(
                "session.sideQuestion",
                json!({
                    "sessionId": SESSION,
                    "branchId": BRANCH,
                    "sideQuestionId": format!("side:g-b-{index}"),
                    "question": marker,
                }),
            )
            .await;
        held_frames.push((index, frame));
    }
    wait_for_side_started(&harness, SESSION, BRANCH, 8).await;

    let rejected_id = third
        .send(
            "session.sideQuestion",
            json!({"sessionId": SESSION, "branchId": BRANCH, "question": "over the global limit"}),
        )
        .await;
    let rejected = third
        .read_until_timeout(rejected_id, Duration::from_secs(2))
        .await
        .expect("global limit must answer immediately with backpressure");
    contract.assert_frame(&rejected, "global backpressure error");
    assert_eq!(rejected["error"]["code"], json!(-32020), "{rejected}");
    assert_eq!(
        rejected["error"]["errorName"],
        json!("backpressure"),
        "{rejected}"
    );
    assert_eq!(
        rejected["error"]["data"]["reason"],
        json!("side_question_backpressure"),
        "{rejected}"
    );
    assert_eq!(
        rejected["error"]["data"]["scope"],
        json!("harness"),
        "{rejected}"
    );
    assert_eq!(
        rejected["error"]["data"]["limit"],
        json!(MAX_ACTIVE_SIDE_QUESTIONS),
        "{rejected}"
    );
    assert_eq!(MAX_ACTIVE_SIDE_QUESTIONS, 8);
    assert_eq!(pet_rpc::server::MAX_SIDE_QUESTIONS_PER_CONNECTION, 4);
    assert_eq!(
        side_started_ids(&harness, SESSION, BRANCH).len(),
        8,
        "global backpressure must not start or register a request"
    );
    assert!(!provider
        .requests()
        .iter()
        .filter(|request| is_side_request(request))
        .any(|request| {
            request
                .messages
                .last()
                .is_some_and(|message| message.text.contains("over the global limit"))
        }));

    // Cancelling one active side question frees its global slot once it finishes.
    let cancel = first
        .call(
            "session.sideQuestionCancel",
            json!({"sessionId": SESSION, "sideQuestionId": "side:g-a-0", "branchId": BRANCH}),
        )
        .await;
    assert_eq!(
        cancel["result"]["status"],
        json!("cancel_requested"),
        "{cancel}"
    );
    let held_frame = held_frames
        .iter()
        .find(|(index, _)| *index == 0)
        .map(|(_, frame)| *frame)
        .expect("first held frame");
    let cancelled = first.read_until(held_frame).await;
    assert_eq!(
        cancelled["result"]["status"],
        json!("cancelled"),
        "{cancelled}"
    );

    let retried = third
        .call(
            "session.sideQuestion",
            json!({
                "sessionId": SESSION,
                "branchId": BRANCH,
                "sideQuestionId": "side:g-after",
                "question": "global after release",
            }),
        )
        .await;
    contract.assert_frame(&retried, "side question after global capacity is released");
    assert!(retried.get("error").is_none(), "{retried}");
    assert_eq!(retried["result"]["status"], json!("completed"));

    drop(first);
    drop(second);
    drop(third);
    wait_for_cancelled(&provider, 8).await;
    let deadline = tokio::time::Instant::now() + Duration::from_secs(8);
    loop {
        let cancelled_events = events_of(&harness, SESSION, BRANCH)
            .iter()
            .filter(|event| event.category == Category::SideQuestionCancelled)
            .count();
        if cancelled_events >= 8 {
            break;
        }
        assert!(
            tokio::time::Instant::now() < deadline,
            "remaining held side questions did not finish after connections closed \
             (have {cancelled_events})"
        );
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    assert_events_schema_valid(&harness, SESSION, BRANCH);
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// Registration ownership for unpolled SideQuestionStart + pre-cancel tombstones
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn dropping_unpolled_side_question_starts_releases_each_registration() {
    let root = temp_root("drop-unpolled");
    let provider = Arc::new(RouterProvider::new("main answer", "side answer"));
    let harness = harness_with(&root, provider.clone());
    for index in 0..MAX_ACTIVE_SIDE_QUESTIONS {
        let id = format!("side:drop-{index}");
        let start = harness
            .begin_side_question(SESSION, Some(BRANCH), "never polled", Some(&id))
            .unwrap_or_else(|fault| panic!("begin {index} within capacity failed: {fault:?}"));
        drop(start);
        let cancel = harness
            .cancel_side_question(SESSION, &id, Some(BRANCH))
            .expect("cancel dropped id");
        assert_eq!(
            cancel.status, "already_finished",
            "dropped unpolled start {index} must release its registration"
        );
        assert_eq!(cancel.final_status.as_deref(), Some("failed"));
    }
    // Repeated silent drops (no cancel between) must not accumulate active entries.
    for index in 0..MAX_ACTIVE_SIDE_QUESTIONS {
        let id = format!("side:silent-drop-{index}");
        let start = harness
            .begin_side_question(SESSION, Some(BRANCH), "silent never polled", Some(&id))
            .unwrap_or_else(|fault| {
                panic!("silent begin {index} within capacity failed: {fault:?}")
            });
        drop(start);
    }
    let start = harness
        .begin_side_question(
            SESSION,
            Some(BRANCH),
            "after drops",
            Some("side:after-drops"),
        )
        .expect("capacity released after unpolled drops");
    let value = tokio::spawn(start.run)
        .await
        .expect("no panic")
        .expect("side question result");
    assert_eq!(value["status"], json!("completed"));
    assert_eq!(value["answer"], json!("side answer"));
    assert!(
        side_requests(&provider).iter().all(|request| !request
            .messages
            .last()
            .is_some_and(|message| message.text.contains("never polled"))),
        "unpolled runs never reached the provider"
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cancelling_an_unpolled_side_question_then_dropping_its_start_cleans_up() {
    let root = temp_root("unpolled-cancel");
    let provider = Arc::new(RouterProvider::new("main answer", "unused"));
    let harness = harness_with(&root, provider);
    let start = harness
        .begin_side_question(
            SESSION,
            Some(BRANCH),
            "cancel before poll",
            Some("side:unpolled-cancel"),
        )
        .expect("begin");
    let cancel = harness
        .cancel_side_question(SESSION, "side:unpolled-cancel", Some(BRANCH))
        .expect("cancel active unpolled");
    assert_eq!(cancel.status, "cancel_requested");
    assert!(cancel.cancel_requested);
    assert!(!cancel.already_requested);
    drop(start);
    let late = harness
        .cancel_side_question(SESSION, "side:unpolled-cancel", Some(BRANCH))
        .expect("late cancel after drop");
    assert_eq!(
        late.status, "already_finished",
        "dropping an unpolled cancelled start must release its active registration"
    );
    assert_eq!(late.final_status.as_deref(), Some("cancelled"));
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn begun_side_question_runs_once_and_finishes_exactly_once() {
    let root = temp_root("begin-normal");
    let provider = Arc::new(RouterProvider::new("main answer", "normal answer"));
    let harness = harness_with(&root, provider);
    let start = harness
        .begin_side_question(SESSION, Some(BRANCH), "normal run", Some("side:normal-1"))
        .expect("begin");
    let value = tokio::spawn(start.run)
        .await
        .expect("no panic")
        .expect("success");
    assert_eq!(value["status"], json!("completed"));
    assert_eq!(value["answer"], json!("normal answer"));
    assert_eq!(value["sideQuestionId"], json!("side:normal-1"));

    let events = events_of(&harness, SESSION, BRANCH);
    assert_eq!(
        events
            .iter()
            .filter(|event| event.category == Category::SideQuestionCompleted
                && event.payload["sideQuestionId"] == json!("side:normal-1"))
            .count(),
        1
    );
    assert_eq!(
        events
            .iter()
            .filter(|event| event.category == Category::SideQuestionFailed)
            .count(),
        0,
        "transferring registration ownership must not double-finish"
    );
    let late = harness
        .cancel_side_question(SESSION, "side:normal-1", Some(BRANCH))
        .expect("late cancel");
    assert_eq!(late.status, "already_finished");
    assert_eq!(late.final_status.as_deref(), Some("completed"));
    let conflict = harness
        .begin_side_question(SESSION, Some(BRANCH), "again", Some("side:normal-1"))
        .err()
        .expect("normal duplicate id conflicts");
    assert_eq!(conflict.code, pet_rpc::RpcCode::InvalidParams);
    assert_eq!(
        conflict
            .data
            .as_ref()
            .and_then(|data| data.get("reason"))
            .and_then(Value::as_str),
        Some("side_question_conflict")
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn pre_cancel_before_ask_yields_authoritative_cancelled_without_provider() {
    let root = temp_root("pre-cancel");
    let provider = Arc::new(RouterProvider::new("main answer", "should not be used"));
    let harness = harness_with(&root, provider.clone());
    run_main_turn(
        &harness,
        SESSION,
        BRANCH,
        "turn:pre-cancel-main",
        "PRE_CANCEL_MAIN context",
    )
    .await;
    let contract = Contract::load();
    let mut client = connect_client(&harness).await;

    let cancel_before = client
        .call(
            "session.sideQuestionCancel",
            json!({
                "sessionId": SESSION,
                "sideQuestionId": "side:pre-1",
                "branchId": BRANCH,
            }),
        )
        .await;
    contract.assert_frame(&cancel_before, "pre-cancel not_found receipt");
    assert!(cancel_before.get("error").is_none(), "{cancel_before}");
    assert_eq!(cancel_before["result"]["status"], json!("not_found"));
    assert_eq!(cancel_before["result"]["cancelRequested"], json!(false));
    assert_eq!(cancel_before["result"]["alreadyRequested"], json!(false));

    let side = client
        .call(
            "session.sideQuestion",
            json!({
                "sessionId": SESSION,
                "branchId": BRANCH,
                "sideQuestionId": "side:pre-1",
                "question": "must never reach provider",
            }),
        )
        .await;
    contract.assert_frame(&side, "pre-cancelled sideQuestion result");
    assert!(side.get("error").is_none(), "{side}");
    assert_eq!(side["result"]["kind"], json!("sideQuestion"));
    assert_eq!(side["result"]["sideQuestionId"], json!("side:pre-1"));
    assert_eq!(side["result"]["status"], json!("cancelled"));
    assert_eq!(side["result"]["error"], json!("cancelled"));
    assert_eq!(
        side["result"]["question"],
        json!("must never reach provider")
    );
    assert!(side["result"].get("answer").is_none());
    assert_eq!(
        side["result"]["cache"]["usedSnapshot"],
        json!(false),
        "a pre-cancelled request short-circuits before reading any snapshot"
    );
    assert!(
        side["result"]["cache"].get("sourceTurnId").is_none(),
        "a pre-cancelled request must not reuse or touch a cached snapshot"
    );
    assert!(
        !side_requests(&provider).iter().any(|request| request
            .messages
            .last()
            .is_some_and(|message| message.text.contains("must never reach provider"))),
        "pre-cancelled request must never call the provider"
    );

    let events = events_of(&harness, SESSION, BRANCH);
    let started = events
        .iter()
        .filter(|event| {
            event.category == Category::SideQuestionStarted
                && event.payload["sideQuestionId"] == json!("side:pre-1")
        })
        .count();
    let cancelled_events: Vec<_> = events
        .iter()
        .filter(|event| {
            event.category == Category::SideQuestionCancelled
                && event.payload["sideQuestionId"] == json!("side:pre-1")
        })
        .collect();
    assert_eq!(
        started, 1,
        "pre-cancel emits the same started event as a normal cancellation"
    );
    assert_eq!(cancelled_events.len(), 1);
    assert_eq!(cancelled_events[0].payload["status"], json!("cancelled"));
    assert_eq!(cancelled_events[0].payload["error"], json!("cancelled"));
    assert_eq!(cancelled_events[0].identity.branch_id, BRANCH);

    let late = client
        .call(
            "session.sideQuestionCancel",
            json!({"sessionId": SESSION, "sideQuestionId": "side:pre-1"}),
        )
        .await;
    assert_eq!(
        late["result"]["status"],
        json!("already_finished"),
        "{late}"
    );
    assert_eq!(late["result"]["finalStatus"], json!("cancelled"));

    let duplicate = client
        .call(
            "session.sideQuestion",
            json!({
                "sessionId": SESSION,
                "branchId": BRANCH,
                "sideQuestionId": "side:pre-1",
                "question": "repeat",
            }),
        )
        .await;
    assert_eq!(duplicate["error"]["code"], json!(-32602), "{duplicate}");
    assert_eq!(
        duplicate["error"]["data"]["reason"],
        json!("side_question_conflict")
    );

    assert_events_schema_valid(&harness, SESSION, BRANCH);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn pre_cancel_is_scoped_by_session_and_branch_and_handles_wildcard() {
    let root = temp_root("pre-cancel-scope");
    let provider = Arc::new(RouterProvider::new("main answer", "side answer"));
    let harness = harness_with(&root, provider.clone());
    let contract = Contract::load();
    let mut client = connect_client(&harness).await;
    let branch_a = "branch:pre-a";
    let branch_b = "branch:pre-b";
    run_main_turn(
        &harness,
        SESSION,
        branch_a,
        "turn:pre-a-main",
        "pre A context",
    )
    .await;
    run_main_turn(
        &harness,
        SESSION,
        branch_b,
        "turn:pre-b-main",
        "pre B context",
    )
    .await;

    // Explicit branch tombstone only cancels that (session, branch, id) identity.
    let cancel_a = client
        .call(
            "session.sideQuestionCancel",
            json!({
                "sessionId": SESSION,
                "sideQuestionId": "side:pre-branch",
                "branchId": branch_a,
            }),
        )
        .await;
    assert_eq!(
        cancel_a["result"]["status"],
        json!("not_found"),
        "{cancel_a}"
    );
    let on_b = client
        .call(
            "session.sideQuestion",
            json!({
                "sessionId": SESSION,
                "branchId": branch_b,
                "sideQuestionId": "side:pre-branch",
                "question": "runs on branch b",
            }),
        )
        .await;
    contract.assert_frame(&on_b, "same id on another branch runs");
    assert!(on_b.get("error").is_none(), "{on_b}");
    assert_eq!(
        on_b["result"]["status"],
        json!("completed"),
        "a pre-cancel on another branch must not cancel this request"
    );
    assert_eq!(on_b["result"]["answer"], json!("side answer"));
    assert!(side_requests(&provider).iter().any(|request| request
        .messages
        .last()
        .is_some_and(|message| message.text.contains("runs on branch b"))));

    // Different session is also a different identity.
    let cancel_session = client
        .call(
            "session.sideQuestionCancel",
            json!({
                "sessionId": "session:someone-else",
                "sideQuestionId": "side:pre-session",
                "branchId": branch_a,
            }),
        )
        .await;
    assert_eq!(cancel_session["result"]["status"], json!("not_found"));
    let other_session = client
        .call(
            "session.sideQuestion",
            json!({
                "sessionId": SESSION,
                "branchId": branch_a,
                "sideQuestionId": "side:pre-session",
                "question": "runs in this session",
            }),
        )
        .await;
    assert_eq!(
        other_session["result"]["status"],
        json!("completed"),
        "{other_session}"
    );

    // A branch-unknown cancel is a wildcard for that session+id.
    let wildcard = client
        .call(
            "session.sideQuestionCancel",
            json!({"sessionId": SESSION, "sideQuestionId": "side:pre-wild"}),
        )
        .await;
    assert_eq!(wildcard["result"]["status"], json!("not_found"));
    let wild_ask = client
        .call(
            "session.sideQuestion",
            json!({
                "sessionId": SESSION,
                "branchId": branch_a,
                "sideQuestionId": "side:pre-wild",
                "question": "wildcard cancelled",
            }),
        )
        .await;
    assert_eq!(
        wild_ask["result"]["status"],
        json!("cancelled"),
        "{wild_ask}"
    );
    assert!(!side_requests(&provider).iter().any(|request| request
        .messages
        .last()
        .is_some_and(|message| message.text.contains("wildcard cancelled"))));
    assert_events_schema_valid(&harness, SESSION, branch_a);
    assert_events_schema_valid(&harness, SESSION, branch_b);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn pre_cancelled_side_question_bypasses_active_capacity() {
    let root = temp_root("pre-cancel-capacity");
    let provider = Arc::new(RouterProvider::new("main answer", "pre cancelled answer"));
    let harness = harness_with(&root, provider.clone());
    let mut held = Vec::new();
    for index in 0..MAX_ACTIVE_SIDE_QUESTIONS {
        let id = format!("side:slot-{index}");
        let start = harness
            .begin_side_question(SESSION, Some(BRANCH), "occupy slot", Some(&id))
            .expect("within global limit");
        held.push(start);
    }
    let blocked = harness
        .begin_side_question(SESSION, Some(BRANCH), "blocked", Some("side:blocked"))
        .err()
        .expect("at capacity");
    assert_eq!(blocked.code, pet_rpc::RpcCode::Backpressure);

    // A pre-cancelled identity is still accepted, does not occupy active, and skips the provider.
    let pre_cancel = harness
        .cancel_side_question(SESSION, "side:pre-over", Some(BRANCH))
        .expect("cancel unknown");
    assert_eq!(pre_cancel.status, "not_found");
    let start = harness
        .begin_side_question(
            SESSION,
            Some(BRANCH),
            "pre over capacity",
            Some("side:pre-over"),
        )
        .expect("pre-cancelled request is not blocked by active capacity");
    let value = tokio::spawn(start.run)
        .await
        .expect("no panic")
        .expect("side question result");
    assert_eq!(value["status"], json!("cancelled"));
    assert_eq!(value["sideQuestionId"], json!("side:pre-over"));
    assert!(
        side_requests(&provider).is_empty(),
        "neither held starts nor a pre-cancelled request reach the provider"
    );
    let still_blocked = harness
        .begin_side_question(
            SESSION,
            Some(BRANCH),
            "still blocked",
            Some("side:still-blocked"),
        )
        .err()
        .expect("still full");
    assert_eq!(still_blocked.code, pet_rpc::RpcCode::Backpressure);

    drop(held);
    let after = harness
        .begin_side_question(
            SESSION,
            Some(BRANCH),
            "after drops",
            Some("side:after-drops"),
        )
        .expect("dropping held starts frees capacity");
    drop(after);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn pre_cancel_tombstones_are_bounded_and_evicted_for_reuse() {
    let root = temp_root("pre-cancel-bounded");
    let provider = Arc::new(RouterProvider::new("main answer", "side answer"));
    let harness = harness_with(&root, provider.clone());
    let probe_limit = 64;
    for index in 0..=probe_limit {
        let id = format!("side:tombstone-{index}");
        let result = harness
            .cancel_side_question(SESSION, &id, Some(BRANCH))
            .expect("cancel unknown");
        assert_eq!(result.status, "not_found");
    }
    // The oldest tombstone was evicted: reusing its id runs normally.
    let start = harness
        .begin_side_question(
            SESSION,
            Some(BRANCH),
            "evicted reuse runs",
            Some("side:tombstone-0"),
        )
        .expect("begin evicted id");
    let value = tokio::spawn(start.run)
        .await
        .expect("no panic")
        .expect("result");
    assert_eq!(
        value["status"],
        json!("completed"),
        "an evicted tombstone must not cancel a later reuse"
    );
    assert_eq!(value["answer"], json!("side answer"));

    // The newest tombstone is still live: the request settles cancelled without a provider call.
    let start = harness
        .begin_side_question(
            SESSION,
            Some(BRANCH),
            "still tombstoned",
            Some(&format!("side:tombstone-{probe_limit}")),
        )
        .expect("begin tombstoned id");
    let value = tokio::spawn(start.run)
        .await
        .expect("no panic")
        .expect("result");
    assert_eq!(value["status"], json!("cancelled"));
    let side = side_requests(&provider);
    assert!(side.iter().any(|request| request
        .messages
        .last()
        .is_some_and(|message| message.text.contains("evicted reuse runs"))));
    assert!(!side.iter().any(|request| request
        .messages
        .last()
        .is_some_and(|message| message.text.contains("still tombstoned"))));
    let _ = std::fs::remove_dir_all(&root);
}

async fn evict_finished_ledger_with_dropped_starts(
    harness: &Arc<Harness>,
    branch: &str,
    prefix: &str,
) {
    for index in 0..256 {
        let filler_id = format!("{prefix}-{index}");
        let filler = harness
            .begin_side_question(SESSION, Some(branch), "evict fill", Some(&filler_id))
            .expect("begin filler");
        drop(filler);
    }
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn explicit_then_wildcard_pre_cancel_is_fully_consumed_before_reuse() {
    let root = temp_root("pre-cancel-consume-forward");
    let provider = Arc::new(RouterProvider::new("main answer", "side answer"));
    let harness = harness_with(&root, provider.clone());
    let branch_a = "branch:consume-a";
    let branch_b = "branch:consume-b";
    let id = "side:consume-both";
    run_main_turn(
        &harness,
        SESSION,
        branch_a,
        "turn:consume-a-main",
        "consume A context",
    )
    .await;
    run_main_turn(
        &harness,
        SESSION,
        branch_b,
        "turn:consume-b-main",
        "consume B context",
    )
    .await;

    assert_eq!(
        harness
            .cancel_side_question(SESSION, id, Some(branch_a))
            .expect("cancel explicit A")
            .status,
        "not_found"
    );
    assert_eq!(
        harness
            .cancel_side_question(SESSION, id, None)
            .expect("cancel wildcard")
            .status,
        "not_found"
    );

    let start = harness
        .begin_side_question(SESSION, Some(branch_a), "cancelled on A", Some(id))
        .expect("begin A");
    let value = tokio::spawn(start.run)
        .await
        .expect("no panic")
        .expect("result");
    assert_eq!(value["status"], json!("cancelled"));
    assert_eq!(value["sideQuestionId"], json!(id));
    assert!(side_requests(&provider).is_empty());

    evict_finished_ledger_with_dropped_starts(&harness, branch_a, "side:evict-forward").await;

    let start = harness
        .begin_side_question(SESSION, Some(branch_b), "runs on B", Some(id))
        .expect("begin B");
    let value = tokio::spawn(start.run)
        .await
        .expect("no panic")
        .expect("result");
    assert_eq!(
        value["status"],
        json!("completed"),
        "a wildcard tombstone left over from A's registration must not cancel B's reuse"
    );
    assert_eq!(value["answer"], json!("side answer"));
    assert_eq!(value["sideQuestionId"], json!(id));
    assert!(side_requests(&provider).iter().any(|request| request
        .messages
        .last()
        .is_some_and(|message| message.text.contains("runs on B"))));
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn wildcard_then_explicit_pre_cancel_consumption_is_order_independent() {
    let root = temp_root("pre-cancel-consume-reverse");
    let provider = Arc::new(RouterProvider::new("main answer", "side answer"));
    let harness = harness_with(&root, provider.clone());
    let branch_a = "branch:reverse-a";
    let branch_b = "branch:reverse-b";
    let id = "side:consume-rev";
    run_main_turn(
        &harness,
        SESSION,
        branch_a,
        "turn:reverse-a-main",
        "reverse A context",
    )
    .await;
    run_main_turn(
        &harness,
        SESSION,
        branch_b,
        "turn:reverse-b-main",
        "reverse B context",
    )
    .await;

    assert_eq!(
        harness
            .cancel_side_question(SESSION, id, None)
            .expect("cancel wildcard")
            .status,
        "not_found"
    );
    assert_eq!(
        harness
            .cancel_side_question(SESSION, id, Some(branch_a))
            .expect("cancel explicit A")
            .status,
        "not_found"
    );

    let start = harness
        .begin_side_question(SESSION, Some(branch_a), "cancelled on A reversed", Some(id))
        .expect("begin A");
    let value = tokio::spawn(start.run)
        .await
        .expect("no panic")
        .expect("result");
    assert_eq!(value["status"], json!("cancelled"));
    assert!(side_requests(&provider).is_empty());

    evict_finished_ledger_with_dropped_starts(&harness, branch_a, "side:evict-reverse").await;

    let conflict = harness
        .begin_side_question(SESSION, Some(branch_a), "runs on A again", Some(id))
        .err()
        .expect("same-scope reuse after finished eviction is refused");
    assert_eq!(
        conflict
            .data
            .as_ref()
            .and_then(|data| data.get("reason"))
            .and_then(Value::as_str),
        Some("side_question_conflict")
    );

    let start = harness
        .begin_side_question(SESSION, Some(branch_b), "runs on B instead", Some(id))
        .expect("begin B reuse");
    let value = tokio::spawn(start.run)
        .await
        .expect("no panic")
        .expect("result");
    assert_eq!(
        value["status"],
        json!("completed"),
        "an explicit A tombstone left over after the wildcard was consumed must not cancel another scope's reuse"
    );
    assert_eq!(value["answer"], json!("side answer"));
    assert!(side_requests(&provider).iter().any(|request| request
        .messages
        .last()
        .is_some_and(|message| message.text.contains("runs on B instead"))));
    let _ = std::fs::remove_dir_all(&root);
}

// ---------------------------------------------------------------------------
// History clear/delete isolation, branch admission, lifecycle and durability
// ---------------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn clear_and_delete_invalidate_old_snapshot_cache_entries() {
    let root = temp_root("clear-delete-snapshot");
    let provider = Arc::new(RouterProvider::new("main answer", "fresh side answer"));
    let harness = harness_with(&root, provider.clone());
    let clear_session = "session:side-clear-snapshot";
    let delete_session = "session:side-delete-snapshot";
    run_main_turn(
        &harness,
        clear_session,
        BRANCH,
        "turn:clear-main",
        "CLEAR_SNAPSHOT_MARKER main context",
    )
    .await;
    run_main_turn(
        &harness,
        delete_session,
        BRANCH,
        "turn:delete-main",
        "DELETE_SNAPSHOT_MARKER main context",
    )
    .await;

    let before_clear = harness
        .ask_side_question(
            clear_session,
            Some(BRANCH),
            "before clear",
            CancelToken::new(),
        )
        .await
        .expect("side question before clear");
    assert_eq!(before_clear.status, "completed");
    assert!(
        before_clear.cache.used_snapshot,
        "the main turn captured a snapshot before clear"
    );
    assert_eq!(
        before_clear.cache.source_turn_id.as_deref(),
        Some("turn:clear-main")
    );

    let mut client = connect_client(&harness).await;
    let clear_identity = main_identity(clear_session, BRANCH, "turn:clear-op");
    let cleared = rpc_invalidate(&mut client, &clear_identity, "clear").await;
    assert_eq!(cleared["result"]["kind"], json!("historyInvalidated"));
    assert_eq!(cleared["result"]["invalidated"], json!(true));
    let after_clear = harness
        .ask_side_question(
            clear_session,
            Some(BRANCH),
            "after clear",
            CancelToken::new(),
        )
        .await
        .expect("side question after clear");
    assert_eq!(after_clear.status, "completed");
    assert!(
        !after_clear.cache.used_snapshot,
        "a snapshot captured before clear must never be reused"
    );
    assert_eq!(after_clear.cache.source_turn_id, None);
    let after_clear_request = side_requests(&provider)
        .into_iter()
        .find(|request| {
            request
                .messages
                .last()
                .is_some_and(|message| message.text.contains("after clear"))
        })
        .expect("after-clear side request");
    assert!(
        !after_clear_request
            .messages
            .iter()
            .any(|message| message.text.contains("CLEAR_SNAPSHOT_MARKER")),
        "cleared context must not reach the side request"
    );

    let delete_identity = main_identity(delete_session, BRANCH, "turn:delete-op");
    let deleted = rpc_invalidate(&mut client, &delete_identity, "delete").await;
    assert_eq!(deleted["result"]["kind"], json!("historyInvalidated"));
    let after_delete = harness
        .ask_side_question(delete_session, None, "after delete", CancelToken::new())
        .await
        .expect("side question after delete");
    assert_eq!(after_delete.status, "completed");
    assert!(
        !after_delete.cache.used_snapshot,
        "a snapshot captured before delete must never be reused"
    );
    assert_eq!(after_delete.cache.source_turn_id, None);
    let after_delete_request = side_requests(&provider)
        .into_iter()
        .find(|request| {
            request
                .messages
                .last()
                .is_some_and(|message| message.text.contains("after delete"))
        })
        .expect("after-delete side request");
    assert!(
        !after_delete_request
            .messages
            .iter()
            .any(|message| message.text.contains("DELETE_SNAPSHOT_MARKER")),
        "deleted context must not reach the side request"
    );
    assert!(
        harness
            .store()
            .history_boundary(&delete_identity)
            .expect("delete boundary")
            .1
    );
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn clear_in_flight_cancels_side_question_and_suppresses_terminal_event() {
    let root = temp_root("clear-in-flight");
    let entered = Arc::new(tokio::sync::Notify::new());
    let provider = Arc::new(
        RouterProvider::new("main answer", "never used")
            .with_question_mode("clear in flight", SideMode::WaitCancel)
            .with_wait_entered(Arc::clone(&entered)),
    );
    let harness = harness_with(&root, provider.clone());
    let mut client = connect_client(&harness).await;
    let id = "side:clear-inflight";
    let frame = client
        .send(
            "session.sideQuestion",
            json!({
                "sessionId": SESSION,
                "branchId": BRANCH,
                "sideQuestionId": id,
                "question": "clear in flight",
            }),
        )
        .await;
    entered.notified().await;
    assert!(
        side_started_ids(&harness, SESSION, BRANCH)
            .iter()
            .any(|started| started == id),
        "the in-flight side question has already emitted started"
    );

    let identity = main_identity(SESSION, BRANCH, "turn:clear-inflight");
    let cleared = rpc_invalidate(&mut client, &identity, "clear").await;
    assert_eq!(cleared["result"]["kind"], json!("historyInvalidated"));
    let response = client
        .read_until_timeout(frame, Duration::from_secs(3))
        .await
        .expect("clear must cancel the in-flight side question");
    assert!(response.get("error").is_none(), "{response}");
    assert_eq!(response["result"]["status"], json!("cancelled"));
    assert_eq!(response["result"]["error"], json!("cancelled"));
    assert!(response["result"].get("answer").is_none());
    assert_eq!(provider.cancelled_count(), 1);

    let events = events_of(&harness, SESSION, BRANCH);
    assert!(
        events
            .iter()
            .any(|event| event.category == Category::SideQuestionStarted
                && event.payload["sideQuestionId"] == json!(id)),
        "the started record predates the clear watermark"
    );
    assert!(
        !events.iter().any(|event| {
            matches!(
                event.category,
                Category::SideQuestionCompleted
                    | Category::SideQuestionFailed
                    | Category::SideQuestionCancelled
            ) && event.payload["sideQuestionId"] == json!(id)
        }),
        "no terminal side-question event may cross the cleanup watermark"
    );
    let visible = harness
        .store()
        .read_visible_events(SESSION, BRANCH, 1, u32::MAX)
        .expect("visible events");
    assert!(
        !visible
            .iter()
            .any(|event| event.payload["sideQuestionId"] == json!(id)),
        "the cleared side question must not be visible again"
    );
    let cancel = client
        .call(
            "session.sideQuestionCancel",
            json!({"sessionId": SESSION, "sideQuestionId": id, "branchId": BRANCH}),
        )
        .await;
    assert_eq!(cancel["result"]["status"], json!("already_finished"));
    assert_eq!(cancel["result"]["finalStatus"], json!("cancelled"));
    assert_events_schema_valid(&harness, SESSION, BRANCH);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn clear_after_finalize_decision_does_not_reexpose_the_terminal_event() {
    let root = temp_root("clear-finalize-race");
    let answer_gate = Arc::new(tokio::sync::Semaphore::new(0));
    let provider = Arc::new(
        RouterProvider::new("main answer", "decided answer")
            .with_question_mode("clear after decision", SideMode::HoldAnswer)
            .with_answer_hold(Arc::clone(&answer_gate)),
    );
    let harness = harness_with(&root, provider.clone());
    let contract = Contract::load();
    let mut client = connect_client(&harness).await;
    let id = "side:clear-race";
    let seam = Seam::arm(&format!("side_question.after_finalize_decision:{id}"));
    let frame = client
        .send(
            "session.sideQuestion",
            json!({
                "sessionId": SESSION,
                "branchId": BRANCH,
                "sideQuestionId": id,
                "question": "clear after decision",
            }),
        )
        .await;
    answer_gate.add_permits(1);
    seam.wait_hit("the terminal decision was made before publishing the final event");
    let identity = main_identity(SESSION, BRANCH, "turn:clear-race");
    let cleared = rpc_invalidate(&mut client, &identity, "clear").await;
    assert_eq!(cleared["result"]["invalidated"], json!(true));
    seam.release();
    let response = client
        .read_until_timeout(frame, Duration::from_secs(3))
        .await
        .expect("the finalized side question still answers");
    contract.assert_frame(&response, "finalized side question after clear");
    assert_eq!(response["result"]["status"], json!("completed"));
    let events = events_of(&harness, SESSION, BRANCH);
    assert!(
        !events.iter().any(|event| {
            matches!(
                event.category,
                Category::SideQuestionCompleted
                    | Category::SideQuestionFailed
                    | Category::SideQuestionCancelled
            ) && event.payload["sideQuestionId"] == json!(id)
        }),
        "a terminal event published after cleanup must be suppressed"
    );
    let visible = harness
        .store()
        .read_visible_events(SESSION, BRANCH, 1, u32::MAX)
        .expect("visible events");
    assert!(!visible
        .iter()
        .any(|event| event.payload["sideQuestionId"] == json!(id)));
    let cancel = client
        .call(
            "session.sideQuestionCancel",
            json!({"sessionId": SESSION, "sideQuestionId": id, "branchId": BRANCH}),
        )
        .await;
    assert_eq!(cancel["result"]["status"], json!("already_finished"));
    assert_eq!(cancel["result"]["finalStatus"], json!("completed"));
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn explicit_branch_admission_rejects_superseded_and_forged_branches_allows_main_and_declared_fork(
) {
    let root = temp_root("branch-admission");
    let provider = Arc::new(RouterProvider::new(
        "main answer",
        "branch admission answer",
    ));
    let harness = harness_with(&root, provider.clone());
    let session = "session:side-old-branch";
    let parent = "branch:old-parent";
    let child = "branch:old-child";
    run_main_turn(
        &harness,
        session,
        parent,
        "turn:old-1",
        "OLD_PARENT_FIRST marker",
    )
    .await;
    run_main_turn(
        &harness,
        session,
        parent,
        "turn:old-2",
        "OLD_PARENT_SECOND marker",
    )
    .await;
    let anchor = events_of(&harness, session, parent)
        .into_iter()
        .find(|event| {
            event.category == Category::UserIntent
                && event.identity.turn_id.as_deref() == Some("turn:old-2")
        })
        .expect("second turn user intent");
    let parent_identity = main_identity(session, parent, "turn:old-2");
    harness
        .store()
        .record_branch_fork(BranchForkRequest::recall(
            &parent_identity,
            "event:old-branch-fork",
            child,
            "turn:old-2",
            anchor.event_id.clone(),
        ))
        .expect("fork declaration recorded");
    assert_eq!(
        harness
            .store()
            .current_history_head(&parent_identity)
            .expect("head"),
        Some(child.to_string())
    );
    let parent_events_before = events_of(&harness, session, parent).len();
    let old = harness
        .ask_side_question(
            session,
            Some(parent),
            "old branch question",
            CancelToken::new(),
        )
        .await
        .expect_err("a superseded parent branch must be refused");
    assert_eq!(old.code, pet_rpc::RpcCode::ProtocolViolation);
    assert_eq!(
        old.data
            .as_ref()
            .and_then(|data| data.get("reason"))
            .and_then(Value::as_str),
        Some("branch_changed")
    );
    assert_eq!(
        events_of(&harness, session, parent).len(),
        parent_events_before,
        "a refused explicit branch writes no event"
    );
    assert!(!side_requests(&provider).iter().any(|request| request
        .messages
        .last()
        .is_some_and(|message| message.text.contains("old branch question"))));

    let declared = harness
        .ask_side_question(
            session,
            Some(child),
            "declared fork question",
            CancelToken::new(),
        )
        .await
        .expect("a declared fork with no local events is admissible");
    assert_eq!(declared.status, "completed");
    assert!(!declared.cache.used_snapshot);
    assert!(events_of(&harness, session, child)
        .iter()
        .any(|event| event.category == Category::SideQuestionCompleted));

    let forged_session = "session:side-forged-branch";
    let forged = harness
        .ask_side_question(
            forged_session,
            Some("branch:forged"),
            "forged branch question",
            CancelToken::new(),
        )
        .await
        .expect_err("a nonexistent branch must not be created by a side question");
    assert_eq!(forged.code, pet_rpc::RpcCode::InvalidParams);
    assert_eq!(
        forged
            .data
            .as_ref()
            .and_then(|data| data.get("reason"))
            .and_then(Value::as_str),
        Some("branch_not_found")
    );
    assert!(
        events_of(&harness, forged_session, "branch:forged").is_empty(),
        "the forged branch has no events after refusal"
    );
    assert!(harness
        .store()
        .list_sessions(PROFILE, "backend:local-harness", None, 200)
        .expect("sessions")
        .iter()
        .all(|row| row.session_id != forged_session || row.branch_id != "branch:forged"));

    let only_session = "session:side-only-branch";
    run_main_turn(
        &harness,
        only_session,
        "branch:only",
        "turn:only-main",
        "only context",
    )
    .await;
    let absent_main = harness
        .ask_side_question(
            only_session,
            Some("branch:main"),
            "absent main",
            CancelToken::new(),
        )
        .await
        .expect_err("branch:main is not implicitly present once another branch exists");
    assert_eq!(absent_main.code, pet_rpc::RpcCode::InvalidParams);
    assert_eq!(
        absent_main
            .data
            .as_ref()
            .and_then(|data| data.get("reason"))
            .and_then(Value::as_str),
        Some("branch_not_found")
    );

    let empty_session = "session:side-empty-main";
    let default_main = harness
        .ask_side_question(
            empty_session,
            Some(BRANCH),
            "empty main question",
            CancelToken::new(),
        )
        .await
        .expect("an empty new session admits default branch:main explicitly");
    assert_eq!(default_main.status, "completed");
    assert!(events_of(&harness, empty_session, BRANCH)
        .iter()
        .any(|event| event.category == Category::SideQuestionCompleted));
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn evicted_and_restarted_scope_ids_cannot_be_reused_and_old_cancel_is_harmless() {
    let root = temp_root("restart-scope-id");
    let branch_a = "branch:scope-a";
    let branch_b = "branch:scope-b";
    let provider1 = Arc::new(RouterProvider::new("main answer", "first side answer"));
    {
        let harness = harness_with(&root, provider1);
        run_main_turn(
            &harness,
            SESSION,
            branch_a,
            "turn:scope-a",
            "SCOPE_A context",
        )
        .await;
        run_main_turn(
            &harness,
            SESSION,
            branch_b,
            "turn:scope-b",
            "SCOPE_B context",
        )
        .await;

        let start = harness
            .begin_side_question(
                SESSION,
                Some(branch_a),
                "evict first",
                Some("side:evict-finished"),
            )
            .expect("begin evict finished");
        let value = tokio::spawn(start.run)
            .await
            .expect("no panic")
            .expect("completed");
        assert_eq!(value["status"], json!("completed"));
        evict_finished_ledger_with_dropped_starts(&harness, branch_a, "side:evict-fill").await;
        let conflict = harness
            .begin_side_question(
                SESSION,
                Some(branch_a),
                "reuse evicted",
                Some("side:evict-finished"),
            )
            .err()
            .expect("a finished id stays reserved after ledger eviction");
        assert_eq!(conflict.code, pet_rpc::RpcCode::InvalidParams);
        assert_eq!(
            conflict
                .data
                .as_ref()
                .and_then(|data| data.get("reason"))
                .and_then(Value::as_str),
            Some("side_question_conflict")
        );

        let start = harness
            .begin_side_question(
                SESSION,
                Some(branch_a),
                "cross branch first",
                Some("side:restart-cross"),
            )
            .expect("begin cross branch first");
        let value = tokio::spawn(start.run)
            .await
            .expect("no panic")
            .expect("completed");
        assert_eq!(value["status"], json!("completed"));
    }

    let provider2 = Arc::new(RouterProvider::new("main answer", "second side answer"));
    let harness = harness_with(&root, provider2.clone());
    let old_cancel = harness
        .cancel_side_question(SESSION, "side:restart-cross", None)
        .expect("cancel old id after restart");
    assert_eq!(
        old_cancel.status, "already_finished",
        "a finished id is known from persistent events after restart"
    );
    assert_eq!(old_cancel.final_status.as_deref(), Some("completed"));
    assert_eq!(old_cancel.branch_id.as_deref(), Some(branch_a));
    assert!(!old_cancel.cancel_requested);
    assert!(!old_cancel.already_requested);

    let same_scope = harness
        .begin_side_question(
            SESSION,
            Some(branch_a),
            "reuse restarted",
            Some("side:restart-cross"),
        )
        .err()
        .expect("the same scope id stays reserved after restart");
    assert_eq!(
        same_scope
            .data
            .as_ref()
            .and_then(|data| data.get("reason"))
            .and_then(Value::as_str),
        Some("side_question_conflict")
    );

    let other_scope = harness
        .begin_side_question(
            SESSION,
            Some(branch_b),
            "runs on b after restart",
            Some("side:restart-cross"),
        )
        .expect("an old cancel must not tombstone-kill another scope's new request");
    let value = tokio::spawn(other_scope.run)
        .await
        .expect("no panic")
        .expect("completed");
    assert_eq!(value["status"], json!("completed"));
    assert_eq!(value["answer"], json!("second side answer"));
    assert!(side_requests(&provider2).iter().any(|request| request
        .messages
        .last()
        .is_some_and(|message| message.text.contains("runs on b after restart"))));
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn cancelling_after_provider_return_preserves_measured_usage() {
    let root = temp_root("usage-after-return");
    let provider = Arc::new(RouterProvider::new("main answer", "measured answer"));
    let harness = harness_with(&root, provider.clone());
    let contract = Contract::load();
    let mut client = connect_client(&harness).await;
    let id = "side:usage-cancel";
    let seam = Seam::arm(&format!("side_question.before_settle:{id}"));
    let frame = client
        .send(
            "session.sideQuestion",
            json!({
                "sessionId": SESSION,
                "branchId": BRANCH,
                "sideQuestionId": id,
                "question": "measured then cancel",
            }),
        )
        .await;
    seam.wait_hit("the provider returned and its measured usage is available");
    let cancel = client
        .call(
            "session.sideQuestionCancel",
            json!({"sessionId": SESSION, "sideQuestionId": id, "branchId": BRANCH}),
        )
        .await;
    assert_eq!(cancel["result"]["status"], json!("cancel_requested"));
    seam.release();
    let response = client
        .read_until_timeout(frame, Duration::from_secs(3))
        .await
        .expect("cancelled after return still answers");
    contract.assert_frame(&response, "cancelled-after-return result");
    assert_eq!(response["result"]["status"], json!("cancelled"));
    assert_eq!(response["result"]["error"], json!("cancelled"));
    assert!(response["result"].get("answer").is_none());
    assert_eq!(response["result"]["usage"]["inputTokens"], json!(120));
    assert_eq!(response["result"]["usage"]["outputTokens"], json!(24));
    assert_eq!(response["result"]["usage"]["cachedInputTokens"], json!(42));
    assert_eq!(response["result"]["cache"]["cacheReadTokens"], json!(42));
    assert_eq!(response["result"]["cache"]["cacheWriteTokens"], json!(7));

    let events = events_of(&harness, SESSION, BRANCH);
    let cancelled = events
        .iter()
        .find(|event| {
            event.category == Category::SideQuestionCancelled
                && event.payload["sideQuestionId"] == json!(id)
        })
        .expect("cancelled event");
    assert_eq!(cancelled.payload["usage"]["inputTokens"], json!(120));
    assert_eq!(cancelled.payload["usage"]["outputTokens"], json!(24));
    let late = client
        .call(
            "session.sideQuestionCancel",
            json!({"sessionId": SESSION, "sideQuestionId": id}),
        )
        .await;
    assert_eq!(late["result"]["status"], json!("already_finished"));
    assert_eq!(late["result"]["finalStatus"], json!("cancelled"));
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn global_capacity_backpressure_precedes_branch_resolution() {
    let root = temp_root("precheck-order");
    let provider = Arc::new(RouterProvider::new("main answer", "side answer"));
    let harness = harness_with(&root, provider.clone());
    let session = "session:side-precheck";
    run_main_turn(
        &harness,
        session,
        "branch:pre-a",
        "turn:pre-a",
        "PRE_A context",
    )
    .await;
    run_main_turn(
        &harness,
        session,
        "branch:pre-b",
        "turn:pre-b",
        "PRE_B context",
    )
    .await;
    let ambiguous = harness
        .begin_side_question(session, None, "ambiguous", Some("side:precheck-ambiguous"))
        .err()
        .expect("two branches without branchId are ambiguous");
    assert_eq!(ambiguous.code, pet_rpc::RpcCode::InvalidParams);
    assert_eq!(
        ambiguous
            .data
            .as_ref()
            .and_then(|data| data.get("reason"))
            .and_then(Value::as_str),
        Some("branch_required")
    );

    let mut held = Vec::new();
    for index in 0..MAX_ACTIVE_SIDE_QUESTIONS {
        let id = format!("side:precheck-slot-{index}");
        held.push(
            harness
                .begin_side_question(session, Some("branch:pre-a"), "occupy", Some(&id))
                .expect("within capacity"),
        );
    }
    let blocked = harness
        .begin_side_question(session, None, "blocked", Some("side:precheck-blocked"))
        .err()
        .expect("global capacity refuses before branch resolution");
    assert_eq!(blocked.code, pet_rpc::RpcCode::Backpressure);
    assert_eq!(
        blocked
            .data
            .as_ref()
            .and_then(|data| data.get("reason"))
            .and_then(Value::as_str),
        Some("side_question_backpressure")
    );
    assert_eq!(
        blocked
            .data
            .as_ref()
            .and_then(|data| data.get("scope"))
            .and_then(Value::as_str),
        Some("harness")
    );
    drop(held);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn capacity_precheck_passes_but_final_reserve_is_atomic() {
    let root = temp_root("reserve-atomic");
    let provider = Arc::new(RouterProvider::new("main answer", "side answer"));
    let harness = harness_with(&root, provider.clone());
    run_main_turn(
        &harness,
        SESSION,
        BRANCH,
        "turn:atomic-main",
        "ATOMIC context",
    )
    .await;
    let mut held = Vec::new();
    for index in 0..MAX_ACTIVE_SIDE_QUESTIONS - 1 {
        let id = format!("side:atomic-hold-{index}");
        held.push(
            harness
                .begin_side_question(SESSION, Some(BRANCH), "occupy", Some(&id))
                .expect("within capacity"),
        );
    }
    let seam = Seam::arm("side_question.after_capacity_precheck:side:atomic");
    let paused_harness = Arc::clone(&harness);
    let (result_tx, result_rx) = std::sync::mpsc::channel();
    let waiter = std::thread::spawn(move || {
        let outcome = paused_harness
            .begin_side_question(SESSION, Some(BRANCH), "atomic request", Some("side:atomic"))
            .map(|_| ());
        let _ = result_tx.send(outcome);
    });
    seam.wait_hit("the request passed the cheap capacity precheck");
    let filler = harness
        .begin_side_question(
            SESSION,
            Some(BRANCH),
            "fills the last slot",
            Some("side:atomic-filler"),
        )
        .expect("the eighth slot is still free when it reserves");
    seam.release();
    waiter.join().expect("paused request thread joins");
    let outcome = result_rx.recv().expect("paused result");
    let fault = outcome.expect_err("the final atomic reserve must re-check capacity");
    assert_eq!(fault.code, pet_rpc::RpcCode::Backpressure);
    assert_eq!(
        fault
            .data
            .as_ref()
            .and_then(|data| data.get("reason"))
            .and_then(Value::as_str),
        Some("side_question_backpressure")
    );
    assert!(
        events_of(&harness, SESSION, BRANCH)
            .iter()
            .all(|event| event.payload["sideQuestionId"] != json!("side:atomic")),
        "the backpressured request never emits an event"
    );
    drop(filler);
    drop(held);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn started_event_write_failure_fails_without_provider_call() {
    let root = temp_root("started-write-fail");
    let provider = Arc::new(RouterProvider::new("main answer", "unused"));
    let harness = harness_with(&root, provider.clone());
    refuse_side_event_category(&root, "side_question_started", "started");
    let result = harness
        .ask_side_question(
            SESSION,
            Some(BRANCH),
            "cannot persist start",
            CancelToken::new(),
        )
        .await
        .expect("a structured side question result is still returned");
    assert_eq!(result.status, "failed");
    assert_eq!(result.answer, None);
    assert!(
        result
            .error
            .as_deref()
            .is_some_and(|error| error.contains("side_question_event_write_failed")),
        "the write failure is surfaced: {:?}",
        result.error
    );
    assert!(
        side_requests(&provider).is_empty(),
        "no provider call happens when the started record cannot be persisted"
    );
    assert!(
        !events_of(&harness, SESSION, BRANCH)
            .iter()
            .any(|event| matches!(
                event.category,
                Category::SideQuestionStarted
                    | Category::SideQuestionCompleted
                    | Category::SideQuestionFailed
                    | Category::SideQuestionCancelled
            )),
        "nothing side-question related persisted"
    );
    let cancel = harness
        .cancel_side_question(SESSION, &result.side_question_id, Some(BRANCH))
        .expect("cancel after started write failure");
    assert_eq!(cancel.status, "already_finished");
    assert_eq!(cancel.final_status.as_deref(), Some("failed"));
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn terminal_event_write_failure_is_reported_failed_not_completed() {
    let root = temp_root("terminal-write-fail");
    let provider = Arc::new(RouterProvider::new("main answer", "persisted? answer"));
    let harness = harness_with(&root, provider.clone());
    let contract = Contract::load();
    refuse_side_event_category(&root, "side_question_completed", "completed");
    let mut client = connect_client(&harness).await;
    let response = client
        .call(
            "session.sideQuestion",
            json!({
                "sessionId": SESSION,
                "branchId": BRANCH,
                "sideQuestionId": "side:terminal-write-fail",
                "question": "completed event cannot persist",
            }),
        )
        .await;
    contract.assert_frame(&response, "terminal event failure response");
    assert!(response.get("error").is_none(), "{response}");
    assert_eq!(response["result"]["status"], json!("failed"));
    assert!(response["result"].get("answer").is_none());
    assert!(
        response["result"]["error"]
            .as_str()
            .is_some_and(|error| error.contains("side_question_event_write_failed")),
        "{response}"
    );
    assert_eq!(response["result"]["usage"]["inputTokens"], json!(120));
    assert_eq!(response["result"]["usage"]["outputTokens"], json!(24));
    let events = events_of(&harness, SESSION, BRANCH);
    assert_eq!(
        events
            .iter()
            .filter(|event| event.category == Category::SideQuestionCompleted)
            .count(),
        0,
        "the completed event was refused"
    );
    assert_eq!(
        events
            .iter()
            .filter(|event| {
                event.category == Category::SideQuestionFailed
                    && event.payload["sideQuestionId"] == json!("side:terminal-write-fail")
            })
            .count(),
        1,
        "the failure is persisted as the single terminal event"
    );
    let cancel = client
        .call(
            "session.sideQuestionCancel",
            json!({"sessionId": SESSION, "sideQuestionId": "side:terminal-write-fail"}),
        )
        .await;
    assert_eq!(cancel["result"]["status"], json!("already_finished"));
    assert_eq!(cancel["result"]["finalStatus"], json!("failed"));
    assert_events_schema_valid(&harness, SESSION, BRANCH);
    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread", worker_threads = 4)]
async fn pre_cancelled_request_does_not_touch_snapshot_lru() {
    let root = temp_root("pre-cancel-lru");
    let provider = Arc::new(RouterProvider::new("main answer", "pre lru answer"));
    let harness = harness_with(&root, provider.clone());
    let session = "session:side-pre-lru";
    for index in 0..4 {
        let branch = format!("branch:pre-lru-{index}");
        let turn = format!("turn:pre-lru-{index}");
        let text = format!("PRE_LRU_{index}_MARKER context");
        run_main_turn(&harness, session, &branch, &turn, &text).await;
    }
    let oldest = "branch:pre-lru-0";
    let next = "branch:pre-lru-1";
    assert_eq!(
        harness
            .cancel_side_question(session, "side:pre-lru", Some(oldest))
            .expect("pre-cancel unknown")
            .status,
        "not_found"
    );
    let start = harness
        .begin_side_question(
            session,
            Some(oldest),
            "pre-cancelled probe",
            Some("side:pre-lru"),
        )
        .expect("pre-cancelled request");
    let value = tokio::spawn(start.run)
        .await
        .expect("no panic")
        .expect("cancelled result");
    assert_eq!(value["status"], json!("cancelled"));
    assert_eq!(value["cache"]["usedSnapshot"], json!(false));
    assert!(value["cache"].get("sourceTurnId").is_none());

    run_main_turn(
        &harness,
        session,
        "branch:pre-lru-4",
        "turn:pre-lru-4",
        "PRE_LRU_4_MARKER context",
    )
    .await;
    let evicted = harness
        .ask_side_question(
            session,
            Some(oldest),
            "oldest still evicted?",
            CancelToken::new(),
        )
        .await
        .expect("side question after eviction");
    assert!(
        !evicted.cache.used_snapshot,
        "the pre-cancelled request must not refresh the oldest snapshot's LRU position"
    );
    let kept = harness
        .ask_side_question(
            session,
            Some(next),
            "second still cached?",
            CancelToken::new(),
        )
        .await
        .expect("side question on second branch");
    assert!(
        kept.cache.used_snapshot,
        "the second-oldest snapshot stays cached when the oldest was not touched"
    );
    assert_eq!(kept.cache.source_turn_id.as_deref(), Some("turn:pre-lru-1"));
    let _ = std::fs::remove_dir_all(&root);
}
