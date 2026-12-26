//! The stream-idle watchdog, end to end: a silent stream ends the turn honestly.
//!
//! Until the watchdog existed, a connection that opened and then neither spoke nor
//! closed held the turn until the request deadline — minutes of looking dead. These
//! cases drive full turns against a scripted provider (no real endpoint) with the
//! watchdog's allowances scaled down to hundreds of milliseconds:
//!
//! * silence before the first chunk gets **one** bounded re-ask, on the same gate
//!   as the empty-completion retry (nothing was produced, so nothing is replayed);
//! * a mid-stream silence is never re-asked — the user already read the first
//!   half — and the terminal says what was preserved;
//! * a slow thinker inside the wide thinking allowance is *not* killed (the
//!   reverse check: the same silence under the first-response allowance dies);
//! * a user cancel during a silence is immediate, not queued behind the watchdog.

use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use serde_json::json;

use pet_kernel::event::{Category, EffectClass, EventEnvelope, RiskLevel, TerminalState};
use pet_kernel::ports::{
    BoxFut, CapabilityState, ModelCapabilities, ModelLimits, PermissionMode, Provider,
    ProviderError, ProviderErrorStage, ProviderOutcome, ProviderRequest, ProviderSink,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, DisplayStream, DisplayUpdate, LoopConfig, ProcessVerifier, RetryBackoff,
    ScriptedBroker, SharedSteering, StreamIdlePolicy, TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedToolCall, ScriptedTurn};
use pet_store::{Store, StoreOptions};
use tokio::sync::Notify;

/// A display sink that keeps what the user was shown, so "the partial answer
/// was not rolled back" is checked against frames, not against a promise.
struct CapturingDisplay {
    text: Mutex<String>,
    notes: Mutex<Vec<String>>,
}

impl CapturingDisplay {
    fn new() -> CapturingDisplay {
        CapturingDisplay {
            text: Mutex::new(String::new()),
            notes: Mutex::new(Vec::new()),
        }
    }
}

impl pet_loop::DisplaySink for CapturingDisplay {
    fn display(&self, update: DisplayUpdate<'_>) {
        if update.stream == DisplayStream::AssistantText {
            self.text.lock().expect("text lock").push_str(update.delta);
        }
    }

    fn diagnostic(&self, _identity: &Identity, _kind: &str, note: &str) {
        self.notes
            .lock()
            .expect("notes lock")
            .push(note.to_string());
    }

    fn durable(&self, _event: &pet_kernel::EventEnvelope) {}
}

/// The watchdog's allowances, scaled down so a turn exercises them in
/// milliseconds instead of seconds. The *ratios* are the production ones'
/// shape: the thinking allowance is by far the widest, and the mid-stream
/// grace is shorter than its allowance.
fn test_policy() -> StreamIdlePolicy {
    StreamIdlePolicy {
        first_response_ms: 300,
        mid_stream_ms: 300,
        mid_stream_grace_ms: 200,
        thinking_ms: 2_000,
    }
}

struct Fixture {
    root: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
    display: Arc<CapturingDisplay>,
    identity: Identity,
}

impl Fixture {
    fn new(label: &str, script: Script) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-stream-idle-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:stream-idle",
            1,
        ))
        .expect("store opens");
        Fixture {
            root,
            store,
            provider: Arc::new(ScriptedProvider::new(script)),
            display: Arc::new(CapturingDisplay::new()),
            identity: Identity::new(
                "profile:test",
                "instance:stream-idle",
                1,
                "backend:local-harness",
                "session:s1",
                "branch:b1",
            )
            .with_turn("turn:t1"),
        }
    }

    fn cleanup(self) {
        drop(self.store);
        let _ = std::fs::remove_dir_all(&self.root);
    }

    async fn run(&self, text: &str, cancel: CancelToken) -> pet_loop::TurnReport {
        self.run_with(text, cancel, self.provider.clone(), test_policy())
            .await
    }

    async fn run_with(
        &self,
        text: &str,
        cancel: CancelToken,
        provider: Arc<dyn Provider>,
        policy: StreamIdlePolicy,
    ) -> pet_loop::TurnReport {
        let tools = pet_tools::registry(&self.root.join("workspace"));
        self.run_configured(text, cancel, provider, tools, |config| {
            config.stream_idle_enabled = true;
            config.stream_idle = policy;
        })
        .await
    }

    async fn run_configured(
        &self,
        text: &str,
        cancel: CancelToken,
        provider: Arc<dyn Provider>,
        tools: pet_kernel::ports::ToolRegistry,
        configure: impl FnOnce(&mut LoopConfig),
    ) -> pet_loop::TurnReport {
        let payload = json!({"text": text});
        let dedup = DedupKey::from_identity(&self.identity, "submission:sub1");
        let receipt = match self
            .store
            .accept_submission(&dedup, &payload, "receipt:r1", None)
            .expect("accept")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("conflict in fixture"),
        };
        let request = TurnRequest {
            identity: self.identity.clone(),
            submission_id: "submission:sub1".to_string(),
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: text.to_string(),
            verification: None,
            attachments: Vec::new(),
        };
        let mut config = LoopConfig {
            provider_id: self.provider.script().provider_id.clone(),
            model_id: self.provider.script().model_id.clone(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        };
        // Tests exercise the retry boundaries in virtual/millisecond time rather than
        // sleeping through the production 500 ms -> 10 s backoff.
        config.retry_backoff = RetryBackoff {
            initial_ms: 1,
            max_ms: 5,
            jitter_ratio: 0.0,
        };
        configure(&mut config);
        config.budget.max_tokens = None;
        config.budget.max_model_requests = Some(8);
        let workspace = self.root.join("workspace");
        let runner = TurnRunner::new(
            self.store.clone(),
            provider,
            tools,
            PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&workspace), 1)
                .journal_root(&pet_kernel::paths::display_path(&self.root.join("store"))),
            Arc::new(ProcessVerifier::new()),
            config,
        );
        runner
            .run_turn(
                request,
                TurnControl {
                    cancel,
                    display: self.display.clone(),
                    approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                    steering: Arc::new(SharedSteering::new()),
                },
            )
            .await
            .expect("the turn runs")
    }

    fn events(&self) -> Vec<EventEnvelope> {
        self.store
            .read_all_events("session:s1", "branch:b1")
            .expect("read events")
    }
}

/// A script whose model says it cannot think, so its requests are *not*
/// reasoning requests and the first-response allowance is the one that
/// applies. (A thinking-capable script gets the wide allowance instead — that
/// is the slow-thinker case below.)
fn non_thinking(turns: Vec<ScriptedTurn>) -> Script {
    let limits = ScriptedProvider::TEST_LIMITS;
    Script::new(turns).with_capabilities(ModelCapabilities::declared(
        limits,
        CapabilityState::Unknown,
        CapabilityState::Unknown,
        CapabilityState::Unsupported,
    ))
}

/// Silence before the first chunk: the endpoint never pronounced, so the turn
/// asks once more — and the second request, which answers, completes it.
#[tokio::test(flavor = "multi_thread")]
async fn silence_before_the_first_chunk_is_reasked_once() {
    let fixture = Fixture::new(
        "reask",
        non_thinking(vec![
            // Ten seconds of silence: far past the 300 ms allowance.
            ScriptedTurn {
                delay_ms: Some(10_000),
                ..ScriptedTurn::text("never sent")
            },
            ScriptedTurn::text("the answer, once re-asked"),
        ]),
    );
    let report = fixture.run("say something", CancelToken::new()).await;

    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "the answer was delivered (this fixture declares no verification): {:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "the answer, once re-asked");
    assert_eq!(
        fixture.provider.call_count(),
        2,
        "one bounded re-ask, and it is a real request"
    );
    assert_eq!(
        report.request_usage.len(),
        2,
        "the cut-off request is a row in the turn's own ledger"
    );
    fixture.cleanup();
}

/// Silence before the first chunk **after a tool has already run**: the request that
/// went silent produced nothing, so it is still asked again. Tool calls of earlier
/// requests are already in the transcript with their results; re-asking replays
/// nothing. (Before 2026-12-18 the gate refused here — `tool_executions == 0` — and
/// ended a long turn on its first provider silence: real runs S2/S4/S5.)
#[tokio::test(flavor = "multi_thread")]
async fn silence_before_the_first_chunk_after_a_tool_ran_is_still_reasked() {
    let fixture = Fixture::new(
        "reask-after-tool",
        non_thinking(vec![
            ScriptedTurn::tool_use(vec![ScriptedToolCall {
                name: "fs.list".to_string(),
                arguments: json!({"path": "."}),
                delay_ms: None,
            }]),
            // Ten seconds of silence: far past the 300 ms allowance.
            ScriptedTurn {
                delay_ms: Some(10_000),
                ..ScriptedTurn::text("never sent")
            },
            ScriptedTurn::text("the answer, once re-asked"),
        ]),
    );
    let report = fixture.run("say something", CancelToken::new()).await;

    assert_eq!(
        report.tool_executions, 1,
        "the tool really ran before the silence: {:?}",
        report.reason_codes
    );
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "the re-ask answered and the turn delivered (no verification declared): {:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "the answer, once re-asked");
    assert_eq!(
        fixture.provider.call_count(),
        3,
        "the tool round, the silent round, and the one bounded re-ask"
    );
    fixture.cleanup();
}

/// Silence twice in a row: the re-ask was already spent, so the turn stops —
/// and the terminal says *stream idle*, with the numbers, not a generic
/// provider error.
#[tokio::test(flavor = "multi_thread")]
async fn silence_before_the_first_chunk_twice_is_an_idle_terminal() {
    let fixture = Fixture::new(
        "twice",
        non_thinking(vec![
            ScriptedTurn {
                delay_ms: Some(10_000),
                ..ScriptedTurn::text("never sent")
            },
            ScriptedTurn {
                delay_ms: Some(10_000),
                ..ScriptedTurn::text("never sent either")
            },
        ]),
    );
    let started = Instant::now();
    let report = fixture.run("say something", CancelToken::new()).await;

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(
        report.reason_codes[0].code, "stream_idle_timeout",
        "the terminal names the silence, not a generic provider error: {:?}",
        report.reason_codes
    );
    let detail = report.reason_codes[0].detail.clone().unwrap_or_default();
    assert!(
        detail.contains("produced nothing"),
        "the detail says which silence it was: {detail}"
    );
    assert!(
        detail.contains("re-ask"),
        "the detail says the re-ask allowance was spent: {detail}"
    );
    assert_eq!(
        fixture.provider.call_count(),
        6,
        "one try plus five bounded re-asks, then the watchdog terminal"
    );
    // The turn ended in bounded time: six ~300 ms allowances, not 10 s sleeps
    // and not a request cap.
    assert!(
        started.elapsed() < Duration::from_secs(12),
        "the watchdog ended the turn promptly: {:?}",
        started.elapsed()
    );
    fixture.cleanup();
}

/// A mid-stream silence: the first half already streamed. No re-ask — the user
/// read that half — and the terminal says what was preserved.
#[tokio::test(flavor = "multi_thread")]
async fn a_mid_stream_silence_is_never_reasked_and_keeps_its_partial_output() {
    let fixture = Fixture::new(
        "mid-stream",
        non_thinking(vec![ScriptedTurn {
            // One character now, the next in ten seconds: content started,
            // then the stream went quiet.
            text: "partial answer that never finishes".to_string(),
            chunk_chars: Some(1),
            chunk_delay_ms: Some(10_000),
            ..ScriptedTurn::text("x")
        }]),
    );
    let started = Instant::now();
    let report = fixture.run("say something", CancelToken::new()).await;

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(
        report.reason_codes[0].code, "stream_idle_timeout",
        "{:?}",
        report.reason_codes
    );
    let detail = report.reason_codes[0].detail.clone().unwrap_or_default();
    assert!(
        detail.contains("partial output"),
        "the detail says content had already streamed: {detail}"
    );
    assert!(
        detail.contains("stays with the user"),
        "the detail says the partial output is not rolled back: {detail}"
    );
    assert_eq!(
        fixture.provider.call_count(),
        1,
        "a stream the user already read is not re-asked"
    );
    // What the user was shown is still exactly the characters that streamed —
    // nothing was rolled back, nothing was added.
    assert_eq!(
        *fixture.display.text.lock().expect("text lock"),
        "p",
        "the one streamed character is still what the user saw"
    );
    assert!(
        started.elapsed() < Duration::from_secs(8),
        "allowance plus one bounded grace, not ten seconds: {:?}",
        started.elapsed()
    );
    fixture.cleanup();
}

/// The reverse check the design owes a slow model: the **same** 500 ms of
/// silence that kills a non-reasoning request (the first-response allowance is
/// 300 ms here) must leave a reasoning request untouched, because a thinking
/// phase may legitimately be silent.
#[tokio::test(flavor = "multi_thread")]
async fn a_slow_thinker_inside_the_thinking_allowance_is_not_killed() {
    let limits = ScriptedProvider::TEST_LIMITS;
    let script = Script::new(vec![ScriptedTurn {
        delay_ms: Some(500),
        reasoning: "considered the question".to_string(),
        ..ScriptedTurn::text("the answer, after thinking")
    }])
    .with_capabilities(ModelCapabilities::declared(
        limits,
        CapabilityState::Unknown,
        CapabilityState::Unknown,
        CapabilityState::Supported,
    ));
    let fixture = Fixture::new("thinker", script);
    let report = fixture.run("say something", CancelToken::new()).await;

    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "500 ms of thinking is inside the 2 000 ms allowance: {:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "the answer, after thinking");
    assert_eq!(
        fixture.provider.call_count(),
        1,
        "no cutoff, no re-ask: the thinker was left alone"
    );
    fixture.cleanup();
}

/// Stop during a silence: the cancel lands immediately — not at the watchdog's
/// threshold, and not at the scripted delay's end.
#[tokio::test(flavor = "multi_thread")]
async fn a_cancel_during_silence_is_immediate() {
    let fixture = Fixture::new(
        "cancel",
        non_thinking(vec![ScriptedTurn {
            delay_ms: Some(30_000),
            ..ScriptedTurn::text("never sent")
        }]),
    );
    let cancel = CancelToken::new();
    let provider = fixture.provider.clone();
    let token = cancel.clone();
    tokio::spawn(async move {
        provider.wait_for_call().await;
        token.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
    });
    let started = Instant::now();
    let report = fixture.run("say something", cancel).await;

    assert_eq!(
        report.terminal_state,
        TerminalState::Cancelled,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.reason_codes[0].code, "user_cancelled");
    assert!(
        started.elapsed() < Duration::from_secs(5),
        "the cancel won over the 300 ms watchdog and the 30 s scripted delay: {:?}",
        started.elapsed()
    );
    assert_eq!(fixture.provider.call_count(), 1);
    fixture.cleanup();
}

/// Arrange for the provider to observe Stop when the cutoff tick is already due,
/// then leave it Pending for one more handshake before it can report attempts.
struct StopAtCutoff {
    waiting: Arc<Notify>,
    acknowledge: Arc<Notify>,
    user_cancel: CancelToken,
}

impl Provider for StopAtCutoff {
    fn provider_id(&self) -> &str {
        "test-scripted"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(ScriptedProvider::TEST_LIMITS)
    }

    fn stream<'a>(
        &'a self,
        _request: ProviderRequest,
        _sink: &'a mut dyn ProviderSink,
        cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            let cutoff = tokio::time::Instant::now() + Duration::from_millis(5);
            self.waiting.notify_one();
            // The watchdog's first tick polls the provider first. Signal Stop
            // in that very poll and hold the acknowledgement until the controller
            // runs, so biased polling alone cannot resolve the tie.
            std::future::poll_fn(|_| {
                if tokio::time::Instant::now() < cutoff {
                    return std::task::Poll::Pending;
                }
                self.user_cancel
                    .cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
                std::task::Poll::Ready(())
            })
            .await;
            cancel.cancelled().await;
            self.acknowledge.notified().await;
            Err(ProviderError::cancelled()
                .with_stage(ProviderErrorStage::Header)
                .with_attempts(3))
        })
    }
}

#[tokio::test(start_paused = true)]
async fn stop_at_the_watchdog_cutoff_preserves_provider_attempts() {
    let fixture = Fixture::new("cutoff-stop", non_thinking(vec![]));
    let cancel = CancelToken::new();
    let provider = Arc::new(StopAtCutoff {
        waiting: Arc::new(Notify::new()),
        acknowledge: Arc::new(Notify::new()),
        user_cancel: cancel.clone(),
    });
    let race = async {
        provider.waiting.notified().await;
        cancel.cancelled().await;
        provider.acknowledge.notify_one();
    };
    let policy = StreamIdlePolicy {
        thinking_ms: 5,
        ..test_policy()
    };
    let (report, ()) = tokio::join!(biased;
        fixture.run_with("say something", cancel.clone(), provider.clone(), policy),
        race,
    );
    assert_eq!(report.terminal_state, TerminalState::Cancelled);
    assert_eq!(report.reason_codes[0].code, "user_cancelled");
    assert_eq!(report.model_calls, 3);
    assert_eq!(report.request_usage.len(), 1);
    assert_eq!(report.request_usage[0].attempt, 3);
    assert_eq!(
        report.terminal_event.payload["usage"]["requests"][0]["attempt"],
        3
    );
    fixture.cleanup();
}

/// A turn-end hook holds failure settlement at its last await before append.
struct HoldFailure {
    entered: Notify,
    release: Notify,
}

impl pet_kernel::ports::Tool for HoldFailure {
    fn descriptor(&self) -> pet_kernel::ports::ToolDescriptor {
        use pet_kernel::ports::*;
        ToolDescriptor {
            name: "test.hold_failure".into(),
            implementation_version: "1".into(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: 1_000,
            max_output_bytes: 1_024,
            approval_requirement: ApprovalRequirement::None,
            description: "Hold the turn-end hook until Stop was requested".into(),
            parameters: json!({"type": "object", "properties": {}}),
        }
    }

    fn prepare(
        &self,
        _: &serde_json::Value,
        _: &pet_kernel::ports::ToolContext,
    ) -> Result<pet_kernel::ports::PreparedCall, pet_kernel::ports::ToolError> {
        unreachable!("not offered in this test")
    }

    fn recheck(
        &self,
        _: &pet_kernel::ports::PreparedCall,
        _: &pet_kernel::ports::ToolContext,
    ) -> Result<pet_kernel::ports::RecheckOutcome, pet_kernel::ports::ToolError> {
        unreachable!("not executed in this test")
    }

    fn execute<'a>(
        &'a self,
        _: &'a pet_kernel::ports::PreparedCall,
        _: pet_kernel::ports::ToolContext,
        _: CancelToken,
    ) -> BoxFut<'a, pet_kernel::ports::ToolExecution> {
        unreachable!("not executed in this test")
    }

    fn on_turn_end<'a>(&'a self, _: &'a Identity) -> BoxFut<'a, Vec<String>> {
        Box::pin(async move {
            self.entered.notify_one();
            self.release.notified().await;
            Vec::new()
        })
    }
}

#[tokio::test(start_paused = true)]
async fn stop_during_failure_settlement_reselects_the_terminal() {
    let fixture = Fixture::new(
        "late-stop",
        non_thinking(vec![ScriptedTurn {
            chunk_chars: Some(1),
            chunk_delay_ms: Some(10_000),
            ..ScriptedTurn::text("partial")
        }]),
    );
    let hold = Arc::new(HoldFailure {
        entered: Notify::new(),
        release: Notify::new(),
    });
    let mut tools = pet_tools::registry(&fixture.root.join("workspace"));
    tools.register(hold.clone());
    let cancel = CancelToken::new();
    let stop = async {
        hold.entered.notified().await;
        cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
        hold.release.notify_one();
    };
    let (report, ()) = tokio::join!(
        fixture.run_configured(
            "say something",
            cancel.clone(),
            fixture.provider.clone(),
            tools,
            |config| {
                config.stream_idle_enabled = true;
                config.stream_idle = test_policy();
            }
        ),
        stop,
    );
    assert_eq!(report.terminal_state, TerminalState::Cancelled);
    assert_eq!(report.reason_codes[0].code, "user_cancelled");
    assert_eq!(report.request_usage.len(), 1);
    assert_eq!(report.request_usage[0].attempt, 1);
    assert!(
        report.execution_quiescent,
        "the watchdog waited for the provider to acknowledge the stop, so the cancelled \
         turn can attest quiescence"
    );
    assert_eq!(
        report.cancel_resolution.unwrap()["quiescenceAttested"],
        true
    );
    assert_eq!(
        fixture
            .events()
            .iter()
            .filter(|event| event.category == Category::TurnTerminal)
            .count(),
        1
    );
    fixture.cleanup();
}

#[tokio::test(start_paused = true)]
async fn the_default_waits_past_the_idle_allowance_for_valid_slow_chunks() {
    let fixture = Fixture::new(
        "default-off",
        non_thinking(vec![ScriptedTurn {
            chunk_chars: Some(4),
            chunk_delay_ms: Some(750),
            ..ScriptedTurn::text("slow but valid")
        }]),
    );
    let report = fixture
        .run_configured(
            "say something",
            CancelToken::new(),
            fixture.provider.clone(),
            pet_tools::registry(&fixture.root.join("workspace")),
            |config| {
                config.stream_idle = StreamIdlePolicy {
                    mid_stream_ms: 2_000,
                    ..test_policy()
                };
                config.request_timeout_ms = 5_000;
            },
        )
        .await;
    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(report.answer, "slow but valid");
    assert_eq!(report.model_calls, 1);
    fixture.cleanup();
}

/// Five pre-output silences are still inside the transient allowance: the sixth
/// request answers and the turn completes, with every retry booked as its own request.
#[tokio::test(flavor = "multi_thread")]
async fn silence_before_the_first_chunk_is_reasked_up_to_five_times() {
    let mut turns: Vec<ScriptedTurn> = (0..5)
        .map(|_| ScriptedTurn {
            delay_ms: Some(10_000),
            ..ScriptedTurn::text("never sent")
        })
        .collect();
    turns.push(ScriptedTurn::text("the answer, after five re-asks"));
    let fixture = Fixture::new("five-reasks", non_thinking(turns));
    let report = fixture.run("say something", CancelToken::new()).await;

    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "{:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "the answer, after five re-asks");
    assert_eq!(fixture.provider.call_count(), 6);
    assert_eq!(report.request_usage.len(), 6);
    fixture.cleanup();
}

/// Stop interrupts a retry backoff promptly instead of waiting it out.
#[tokio::test(flavor = "multi_thread")]
async fn stop_interrupts_the_retry_backoff() {
    let fixture = Fixture::new(
        "backoff-stop",
        non_thinking(vec![ScriptedTurn {
            delay_ms: Some(10_000),
            ..ScriptedTurn::text("never sent")
        }]),
    );
    let cancel = CancelToken::new();
    let provider = fixture.provider.clone();
    let token = cancel.clone();
    tokio::spawn(async move {
        provider.wait_for_call().await;
        // Wait until the first silent stream has been cut and the long backoff has
        // begun (test_policy allows 300 ms + 200 ms grace at most before a second
        // request could arrive).
        tokio::time::sleep(Duration::from_millis(900)).await;
        token.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
    });
    let started = Instant::now();
    let report = fixture
        .run_configured(
            "say something",
            cancel,
            fixture.provider.clone(),
            pet_tools::registry(&fixture.root.join("workspace")),
            |config| {
                config.stream_idle = test_policy();
                config.retry_backoff = RetryBackoff {
                    initial_ms: 5_000,
                    max_ms: 5_000,
                    jitter_ratio: 0.0,
                };
            },
        )
        .await;
    assert_eq!(report.terminal_state, TerminalState::Cancelled);
    assert_eq!(report.reason_codes[0].code, "user_cancelled");
    assert_eq!(fixture.provider.call_count(), 1);
    assert!(
        started.elapsed() < Duration::from_secs(3),
        "Stop must interrupt the backoff: {:?}",
        started.elapsed()
    );
    fixture.cleanup();
}

/// The regression guard: a normal stream — chunks well inside every allowance —
/// behaves exactly as it did before the watchdog existed.
#[tokio::test(flavor = "multi_thread")]
async fn a_normal_stream_inside_every_allowance_is_untouched() {
    let fixture = Fixture::new(
        "normal",
        non_thinking(vec![ScriptedTurn {
            chunk_chars: Some(4),
            chunk_delay_ms: Some(20),
            ..ScriptedTurn::text("an ordinary answer, streamed in small pieces")
        }]),
    );
    let report = fixture.run("say something", CancelToken::new()).await;

    assert_eq!(report.terminal_state, TerminalState::DeliveredUnverified);
    assert_eq!(
        report.answer,
        "an ordinary answer, streamed in small pieces"
    );
    assert_eq!(fixture.provider.call_count(), 1);
    assert_eq!(
        *fixture.display.text.lock().expect("text lock"),
        "an ordinary answer, streamed in small pieces",
        "the user saw the same bytes the turn recorded"
    );
    let terminal = fixture
        .events()
        .into_iter()
        .filter(|event| event.category == Category::TurnTerminal)
        .count();
    assert_eq!(terminal, 1, "exactly one terminal, as before");
    fixture.cleanup();
}
