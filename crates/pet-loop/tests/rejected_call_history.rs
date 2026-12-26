use std::collections::VecDeque;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use pet_kernel::event::{Category, ReasonCode};
use pet_kernel::ports::{
    BoxFut, ChatMessage, FinishReason, ModelLimits, Provider, ProviderError, ProviderOutcome,
    ProviderRequest, ProviderSink, Role, ToolCallDraft, Usage, WireToolCall,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, RetryBackoff, ScriptedBroker, SharedSteering,
    StreamIdlePolicy, TurnControl, TurnReport, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};
use serde_json::{json, Value};

const SESSION: &str = "session:rejected-history";
const BRANCH: &str = "branch:main";

fn temp_root(label: &str) -> PathBuf {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-loop-rejected-history-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(&root).expect("workspace dir");
    root
}

fn tool_reply(tool_name: &str, arguments: Value) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(20, 8),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![ToolCallDraft {
            call_index: 0,
            tool_name: tool_name.to_string(),
            arguments,
        }],
        attempts: 1,
    }
}

fn text_reply(text: &str) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::Stop,
        usage: Usage::reported(20, 8),
        text: text.to_string(),
        reasoning: String::new(),
        tool_calls: Vec::new(),
        attempts: 1,
    }
}

struct ScriptedProvider {
    outcomes: Mutex<VecDeque<ProviderOutcome>>,
    requests: Arc<Mutex<Vec<Vec<ChatMessage>>>>,
}

impl Provider for ScriptedProvider {
    fn provider_id(&self) -> &str {
        "provider:rejected-history"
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
        let outcome = self
            .outcomes
            .lock()
            .expect("outcomes")
            .pop_front()
            .expect("script covers every model request");
        Box::pin(async move {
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

struct Fixture {
    store: Store,
    runner: TurnRunner,
}

fn open_fixture(label: &str, provider: Arc<dyn Provider>, config: LoopConfig) -> Fixture {
    let root = temp_root(label);
    std::fs::write(root.join("note.txt"), b"hello world\n").expect("seed file");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:rejected-history",
        "instance:rejected-history",
        1,
    ))
    .expect("store opens");
    let policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&root), 1)
        .journal_root(&pet_kernel::paths::display_path(&root.join("store")));
    let mut config = config;
    config.provider_id = "provider:rejected-history".to_string();
    config.model_id = "model:rejected-history".to_string();
    config.fish_school_enabled = false;
    config.turn_checkpoints = false;
    let runner = TurnRunner::new(
        store.clone(),
        provider,
        pet_tools::registry(&root),
        policy,
        Arc::new(ProcessVerifier::new()),
        config,
    );
    Fixture { store, runner }
}

async fn run_one_turn(
    store: &Store,
    runner: &TurnRunner,
    turn_id: &str,
    submission_id: &str,
    text: &str,
) -> TurnReport {
    let identity = Identity::new(
        "profile:rejected-history",
        "instance:rejected-history",
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn(turn_id);
    let payload = json!({"text": text});
    let dedup = DedupKey::from_identity(&identity, submission_id);
    let receipt = match store
        .accept_submission(
            &dedup,
            &payload,
            &format!("receipt:{}", submission_id.replace(':', "-")),
            None,
        )
        .expect("accept submission")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("fresh submission id {submission_id}"),
    };
    let request = TurnRequest {
        identity,
        submission_id: submission_id.to_string(),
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
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    runner
        .run_turn(request, control)
        .await
        .expect("turn settles with a report")
}

fn find_pair<'a>(
    messages: &'a [ChatMessage],
    tool_name: &str,
    text_needle: &str,
) -> Option<(&'a WireToolCall, &'a ChatMessage)> {
    for message in messages {
        if message.role != Role::Assistant {
            continue;
        }
        for call in &message.tool_calls {
            if call.name != tool_name {
                continue;
            }
            if let Some(answer) = messages.iter().find(|candidate| {
                candidate.role == Role::Tool
                    && candidate.tool_call_id == call.id
                    && candidate.text.contains(text_needle)
            }) {
                return Some((call, answer));
            }
        }
    }
    None
}

fn assert_pairs_closed(messages: &[ChatMessage]) {
    let mut open: Vec<String> = Vec::new();
    for message in messages {
        match message.role {
            Role::Assistant => {
                assert!(
                    open.is_empty(),
                    "unanswered calls before assistant: {open:?}"
                );
                open = message
                    .tool_calls
                    .iter()
                    .map(|call| call.id.clone())
                    .collect();
            }
            Role::Tool => {
                let position = open
                    .iter()
                    .position(|id| id == &message.tool_call_id)
                    .unwrap_or_else(|| {
                        panic!(
                            "dangling tool answer {} in {messages:#?}",
                            message.tool_call_id
                        )
                    });
                open.remove(position);
            }
            _ => assert!(
                open.is_empty(),
                "non-tool message while calls open: {open:?}"
            ),
        }
    }
    assert!(
        open.is_empty(),
        "unanswered calls at end of request: {open:?}"
    );
}

fn assert_no_secret_in_messages(messages: &[ChatMessage], secret: &str) {
    for message in messages {
        assert!(
            !message.text.contains(secret),
            "secret leaked into message text: {message:?}"
        );
        for call in &message.tool_calls {
            assert!(
                !call.arguments.contains(secret),
                "secret leaked into tool arguments: {call:?}"
            );
        }
    }
}

fn assert_store_and_c5_clean(store: &Store, secret: &str, refused_tool: &str) {
    let events = store
        .read_all_events(SESSION, BRANCH)
        .expect("read branch events");
    let mut refused_results = Vec::new();
    for event in &events {
        if event.category == Category::ToolCall {
            assert_ne!(
                event.payload["toolName"].as_str(),
                Some(refused_tool),
                "a pre-operation refusal must never write a tool_call record"
            );
        }
        let serialized = serde_json::to_string(&event.payload).expect("payload json");
        assert!(
            !serialized.contains(secret),
            "secret leaked into durable event payload: {serialized}"
        );
        if event.category == Category::ToolResult
            && event.payload["pairState"] == "unpaired_synthetic"
            && event.payload["toolName"] == refused_tool
        {
            assert_eq!(event.payload["outcome"], "not_started");
            assert!(event.payload.get("effectClass").is_none());
            assert!(event.payload["summary"].is_string());
            if let Some(digest) = event.payload["outputRef"]["digest"].as_str() {
                let bytes = store.get_blob(digest).expect("output blob readable");
                assert!(!String::from_utf8_lossy(&bytes).contains(secret));
            }
            refused_results.push(event.payload.clone());
        }
    }
    assert_eq!(
        refused_results.len(),
        1,
        "exactly one synthetic refusal result for {refused_tool}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn unknown_tool_refusal_survives_round_three_next_turn_and_cold_rebuild() {
    let secret = "SECRET_ARG_BODY_MUST_NOT_TRAVEL_7721";
    let provider = Arc::new(ScriptedProvider {
        outcomes: Mutex::new(
            vec![
                tool_reply("fs.writ", json!({"path": "note.txt", "content": secret})),
                tool_reply("fs.read", json!({"path": "note.txt"})),
                text_reply("turn one done"),
                text_reply("turn two done"),
            ]
            .into(),
        ),
        requests: Arc::new(Mutex::new(Vec::new())),
    });
    let requests_handle = provider.requests.clone();
    let fixture = open_fixture(
        "unknown-tool",
        provider,
        LoopConfig {
            environment_tail: false,
            ..LoopConfig::default()
        },
    );

    let first = run_one_turn(
        &fixture.store,
        &fixture.runner,
        "turn:rejected-1",
        "submission:rejected-1",
        "first request",
    )
    .await;
    assert_eq!(
        first.terminal_state,
        pet_kernel::event::TerminalState::DeliveredUnverified
    );

    run_one_turn(
        &fixture.store,
        &fixture.runner,
        "turn:rejected-2",
        "submission:rejected-2",
        "second turn user ask",
    )
    .await;

    let all_requests = requests_handle.lock().expect("requests");
    assert_eq!(
        all_requests.len(),
        4,
        "3 rounds in turn 1 + 1 round in turn 2"
    );
    assert_pairs_closed(&all_requests[0]);
    assert_pairs_closed(&all_requests[1]);
    assert_pairs_closed(&all_requests[2]);
    assert_pairs_closed(&all_requests[3]);

    assert!(
        find_pair(&all_requests[1], "fs.writ", "unknown tool").is_some(),
        "round 2 must already show the refusal (baseline behavior)"
    );
    let (round3_call, round3_answer) = find_pair(&all_requests[2], "fs.writ", "unknown tool")
        .expect("round 3 still carries the refused call and its refusal answer");
    assert_eq!(round3_answer.tool_call_id, round3_call.id);
    assert!(
        !round3_call.arguments.contains(secret),
        "round 3 call arguments must not replay raw refused content: {round3_call:?}"
    );

    let turn2_messages = &all_requests[3];
    let (turn2_call, turn2_answer) = find_pair(turn2_messages, "fs.writ", "unknown tool")
        .expect("next turn's cold store assembly still carries the refused pair");
    assert_eq!(turn2_answer.tool_call_id, turn2_call.id);
    for round in all_requests.iter() {
        assert_no_secret_in_messages(round, secret);
    }
    let pair_position = turn2_messages
        .iter()
        .position(|message| {
            message
                .tool_calls
                .iter()
                .any(|call| call.id == turn2_call.id)
        })
        .expect("assistant pair message position");
    let user_position = turn2_messages
        .iter()
        .rposition(|message| {
            message.role == Role::User && message.text.contains("second turn user ask")
        })
        .expect("turn 2 user ask position");
    assert!(
        pair_position < user_position,
        "the refusal pair belongs in canonical history before turn 2's new ask: {turn2_messages:#?}"
    );
    drop(all_requests);
    assert_store_and_c5_clean(&fixture.store, secret, "fs.writ");
}

#[tokio::test(flavor = "multi_thread")]
async fn invalid_fs_write_arguments_stay_out_of_disk_and_wire_but_reason_survives() {
    let secret = "SECRET_FS_WRITE_BODY_6619";
    let provider = Arc::new(ScriptedProvider {
        outcomes: Mutex::new(
            vec![
                tool_reply("fs.write", json!({"path": 123, "content": secret})),
                text_reply("answered after invalid arguments"),
                text_reply("answered in turn two"),
            ]
            .into(),
        ),
        requests: Arc::new(Mutex::new(Vec::new())),
    });
    let requests_handle = provider.requests.clone();
    let fixture = open_fixture(
        "invalid-args",
        provider,
        LoopConfig {
            environment_tail: false,
            ..LoopConfig::default()
        },
    );

    let first = run_one_turn(
        &fixture.store,
        &fixture.runner,
        "turn:invalid-1",
        "submission:invalid-1",
        "write the note",
    )
    .await;
    assert!(matches!(
        first.terminal_state,
        pet_kernel::event::TerminalState::DeliveredUnverified
            | pet_kernel::event::TerminalState::Failed
    ));
    run_one_turn(
        &fixture.store,
        &fixture.runner,
        "turn:invalid-2",
        "submission:invalid-2",
        "what happened?",
    )
    .await;

    let all_requests = requests_handle.lock().expect("requests");
    assert_eq!(all_requests.len(), 3);
    for (index, round) in all_requests.iter().enumerate() {
        assert_no_secret_in_messages(round, secret);
        assert_pairs_closed(round);
        let _ = index;
    }
    let refusal_summary = fixture
        .store
        .read_all_events(SESSION, BRANCH)
        .expect("events")
        .into_iter()
        .find(|event| {
            event.category == Category::ToolResult
                && event.payload["pairState"] == "unpaired_synthetic"
        })
        .and_then(|event| event.payload["summary"].as_str().map(str::to_string))
        .expect("durable refusal summary");
    assert!(!refusal_summary.is_empty());
    assert!(
        find_pair(&all_requests[1], "fs.write", &refusal_summary).is_some(),
        "round 2 sees the argument rejection"
    );
    let (_, next_turn_answer) = find_pair(&all_requests[2], "fs.write", &refusal_summary)
        .expect("next turn still sees the invalid-arguments refusal and its reason");
    assert!(!next_turn_answer.tool_call_id.is_empty());
    drop(all_requests);
    assert_store_and_c5_clean(&fixture.store, secret, "fs.write");
}

struct StallingSecondCallProvider {
    calls: AtomicUsize,
    requests: Arc<Mutex<Vec<Vec<ChatMessage>>>>,
}

impl Provider for StallingSecondCallProvider {
    fn provider_id(&self) -> &str {
        "provider:rejected-history"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(ModelLimits::declared(131_072, 8_192).expect("limits"))
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.requests
            .lock()
            .expect("requests")
            .push(request.messages.clone());
        let call = self.calls.fetch_add(1, Ordering::SeqCst);
        Box::pin(async move {
            match call {
                0 => {
                    let outcome = tool_reply("fs.writ", json!({"path": "note.txt"}));
                    for draft in &outcome.tool_calls {
                        sink.on_tool_call(draft.clone());
                    }
                    sink.on_usage(outcome.usage.clone());
                    Ok(outcome)
                }
                1 => {
                    cancel.cancelled().await;
                    Err(ProviderError::cancelled().with_attempts(1))
                }
                2 => {
                    let text = "reasked after idle timeout";
                    sink.on_text(text);
                    sink.on_usage(Usage::reported(20, 6));
                    Ok(text_reply(text))
                }
                other => panic!("unexpected extra model call {other}"),
            }
        })
    }
}

#[tokio::test(flavor = "current_thread", start_paused = true)]
async fn refusal_stays_visible_on_idle_timeout_reask() {
    let provider = Arc::new(StallingSecondCallProvider {
        calls: AtomicUsize::new(0),
        requests: Arc::new(Mutex::new(Vec::new())),
    });
    let requests_handle = provider.requests.clone();
    let fixture = open_fixture(
        "idle-reask",
        provider,
        LoopConfig {
            environment_tail: false,
            stream_idle_enabled: true,
            stream_idle: StreamIdlePolicy {
                first_response_ms: 80,
                mid_stream_ms: 80,
                mid_stream_grace_ms: 20,
                thinking_ms: 80,
            },
            retry_backoff: RetryBackoff {
                initial_ms: 1,
                max_ms: 2,
                jitter_ratio: 0.0,
            },
            ..LoopConfig::default()
        },
    );

    let report = run_one_turn(
        &fixture.store,
        &fixture.runner,
        "turn:idle-1",
        "submission:idle-1",
        "trigger idle reask",
    )
    .await;
    assert_eq!(report.answer, "reasked after idle timeout");
    assert!(
        report
            .reason_codes
            .iter()
            .all(|code: &ReasonCode| code.code != "stream_idle_timeout"),
        "the retried idle timeout recovered: {:?}",
        report.reason_codes
    );

    let all_requests = requests_handle.lock().expect("requests");
    assert_eq!(
        all_requests.len(),
        3,
        "initial ask + stalled attempt + one re-ask"
    );
    for round in all_requests.iter() {
        assert_pairs_closed(round);
    }
    assert!(
        find_pair(&all_requests[1], "fs.writ", "unknown tool").is_some(),
        "the stalled second request itself carried the refusal"
    );
    assert!(
        find_pair(&all_requests[2], "fs.writ", "unknown tool").is_some(),
        "the idle-timeout re-ask must still carry the refusal the stalled request never served"
    );
}
