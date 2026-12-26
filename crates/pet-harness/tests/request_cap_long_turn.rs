//! Regression: a real high-effort reasoning request may run for minutes while still
//! streaming progress. There is no default per-request absolute deadline (300 s idle
//! reset by every valid chunk), silence is the stream-idle watchdog's job, and the
//! turn's explicit wall clock and Stop keep priority over both.

use std::path::PathBuf;
use std::sync::Arc;
use std::time::Duration;

use serde_json::json;

use pet_kernel::event::TerminalState;
use pet_kernel::ports::{CapabilityState, ModelCapabilities, PermissionMode};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, DisplayUpdate, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering,
    StreamIdlePolicy, TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_providers::{Script, ScriptedProvider, ScriptedTurn};
use pet_store::{Store, StoreOptions};
use tokio::time::Instant;

struct Fixture {
    root: PathBuf,
    store: Store,
    provider: Arc<ScriptedProvider>,
    identity: Identity,
}

impl Fixture {
    fn new(label: &str, script: Script) -> Fixture {
        let root = std::env::temp_dir().join(format!(
            "pet-request-cap-{label}-{}-{}",
            std::process::id(),
            pet_kernel::time::now_epoch_millis()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:test",
            "instance:request-cap",
            1,
        ))
        .expect("store opens");
        Fixture {
            root,
            store,
            provider: Arc::new(ScriptedProvider::new(script)),
            identity: Identity::new(
                "profile:test",
                "instance:request-cap",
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
        self.run_configured(text, cancel, |_config| {}).await
    }

    async fn run_configured(
        &self,
        text: &str,
        cancel: CancelToken,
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
            stream_idle_enabled: true,
            stream_idle: StreamIdlePolicy::default(),
            ..LoopConfig::default()
        };
        configure(&mut config);
        config.budget.max_tokens = None;
        config.budget.max_model_requests = Some(8);
        let workspace = self.root.join("workspace");
        let runner = TurnRunner::new(
            self.store.clone(),
            self.provider.clone(),
            pet_tools::registry(&workspace),
            PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&workspace), 1)
                .journal_root(&pet_kernel::paths::display_path(&self.root.join("store"))),
            Arc::new(ProcessVerifier::new()),
            config,
        );
        let display = Arc::new(NoopDisplay);
        runner
            .run_turn(
                request,
                TurnControl {
                    cancel,
                    display,
                    approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
                    steering: Arc::new(SharedSteering::new()),
                },
            )
            .await
            .expect("the turn runs")
    }
}

struct NoopDisplay;

impl pet_loop::DisplaySink for NoopDisplay {
    fn display(&self, _update: DisplayUpdate<'_>) {}
    fn diagnostic(&self, _identity: &Identity, _kind: &str, _note: &str) {}
    fn durable(&self, _event: &pet_kernel::EventEnvelope) {}
}

fn reasoning_script(turns: Vec<ScriptedTurn>) -> Script {
    let limits = ScriptedProvider::TEST_LIMITS;
    Script::new(turns).with_capabilities(ModelCapabilities::declared(
        limits,
        CapabilityState::Unknown,
        CapabilityState::Unknown,
        CapabilityState::Supported,
    ))
}

/// A high-effort request streaming reasoning and text for about 300 virtual
/// seconds is healthy progress, not a stall: the old 120 s cap cut it off, the
/// 600 s default leaves it alone.
#[tokio::test(start_paused = true)]
async fn progressing_reasoning_past_the_old_cap_is_not_cut_off() {
    assert_eq!(
        LoopConfig::default().request_timeout_ms,
        0,
        "no fixed per-request absolute deadline by default"
    );
    assert!(
        LoopConfig::default().stream_idle_enabled,
        "the stream-idle watchdog is enabled by default"
    );
    let fixture = Fixture::new(
        "progress",
        reasoning_script(vec![ScriptedTurn {
            reasoning: "r".repeat(8),
            text: "ok".to_string(),
            chunk_chars: Some(1),
            chunk_delay_ms: Some(30_000),
            ..ScriptedTurn::text("")
        }]),
    );
    let started = Instant::now();
    let report = fixture.run("think hard", CancelToken::new()).await;
    let elapsed = started.elapsed();

    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "a progressing request past 120 s must not be killed: {:?}",
        report.reason_codes
    );
    assert_eq!(report.answer, "ok");
    assert_eq!(report.model_calls, 1);
    assert_eq!(report.request_usage.len(), 1);
    assert!(
        elapsed > Duration::from_secs(120),
        "the regression only counts if the stream ran past the old cap: {elapsed:?}"
    );
    assert!(elapsed < Duration::from_secs(600));
    let codes: Vec<&str> = report
        .reason_codes
        .iter()
        .map(|code| code.code.as_str())
        .collect();
    assert!(!codes.contains(&"provider_error"), "{codes:?}");
    assert!(!codes.contains(&"stream_idle_timeout"), "{codes:?}");
    fixture.cleanup();
}

/// Silence is still the watchdog's job: with default policy a silent reasoning
/// request is ended at the thinking allowance (one bounded re-ask), well before
/// the 600 s request cap.
#[tokio::test(start_paused = true)]
async fn silent_reasoning_is_still_ended_by_the_idle_watchdog() {
    let silent = || ScriptedTurn {
        delay_ms: Some(700_000),
        ..ScriptedTurn::text("never sent")
    };
    let fixture = Fixture::new("silent", reasoning_script(vec![silent(), silent()]));
    let started = Instant::now();
    let report = fixture.run("think silently", CancelToken::new()).await;
    let elapsed = started.elapsed();

    assert_eq!(report.terminal_state, TerminalState::Failed);
    assert_eq!(
        report.reason_codes[0].code, "stream_idle_timeout",
        "a truly silent stream is a watchdog fact: {:?}",
        report.reason_codes
    );
    assert_eq!(
        fixture.provider.call_count(),
        6,
        "one try plus five bounded re-asks"
    );
    assert!(
        elapsed >= Duration::from_secs(300),
        "the first cutoff is the 300 s thinking allowance: {elapsed:?}"
    );
    assert!(
        elapsed < Duration::from_secs(2_100),
        "six 300 s allowances plus backoff, not an infinite hang: {elapsed:?}"
    );
    fixture.cleanup();
}

/// A valid stream that keeps producing chunks survives past the old 600 s whole-request
/// deadline: no hidden per-request or reqwest total timeout cuts it while chunks arrive.
#[tokio::test(start_paused = true)]
async fn valid_chunks_keep_a_stream_alive_past_600_seconds() {
    let fixture = Fixture::new(
        "past-600",
        reasoning_script(vec![ScriptedTurn {
            // 26 one-character chunks, 30 s apart = 780 s of live progress, with every
            // inter-chunk gap inside the 300 s default idle allowance.
            text: "x".repeat(26),
            chunk_chars: Some(1),
            chunk_delay_ms: Some(30_000),
            ..ScriptedTurn::text("")
        }]),
    );
    let started = Instant::now();
    let report = fixture.run("keep streaming", CancelToken::new()).await;
    let elapsed = started.elapsed();
    assert_eq!(
        report.terminal_state,
        TerminalState::DeliveredUnverified,
        "a live stream past 600 s must not be cut: {:?}",
        report.reason_codes
    );
    assert_eq!(report.model_calls, 1);
    assert_eq!(report.request_usage.len(), 1);
    assert!(
        elapsed > Duration::from_secs(600),
        "the regression only counts if the stream ran past the old 600 s cap: {elapsed:?}"
    );
    fixture.cleanup();
}

/// The turn's own wall-clock deadline still wins over the wider request cap.
#[tokio::test(start_paused = true)]
async fn explicit_turn_deadline_still_wins_over_the_request_cap() {
    let fixture = Fixture::new(
        "deadline",
        reasoning_script(vec![ScriptedTurn {
            delay_ms: Some(700_000),
            ..ScriptedTurn::text("never sent")
        }]),
    );
    let started = Instant::now();
    let report = fixture
        .run_configured("think past the turn budget", CancelToken::new(), |config| {
            config.budget.max_wall_clock_ms = 5_000;
            config.wall_clock_explicit = true;
        })
        .await;
    let elapsed = started.elapsed();

    let codes: Vec<&str> = report
        .reason_codes
        .iter()
        .map(|code| code.code.as_str())
        .collect();
    assert!(
        codes.contains(&"budget_wall_clock"),
        "the tighter turn deadline is the bound that fires: {codes:?}"
    );
    assert_eq!(fixture.provider.call_count(), 1);
    assert!(
        elapsed < Duration::from_secs(60),
        "the 5 s turn deadline ends the request: {elapsed:?}"
    );
    fixture.cleanup();
}

/// Stop during a long request is still immediate, not delayed by the request cap.
#[tokio::test(start_paused = true)]
async fn cancel_during_a_long_request_is_still_immediate() {
    let fixture = Fixture::new(
        "cancel",
        reasoning_script(vec![ScriptedTurn {
            delay_ms: Some(700_000),
            ..ScriptedTurn::text("never sent")
        }]),
    );
    let cancel = CancelToken::new();
    let canceller = {
        let cancel = cancel.clone();
        async move {
            tokio::time::sleep(Duration::from_secs(5)).await;
            cancel.cancel("user_stop", &pet_kernel::time::now_rfc3339_millis());
        }
    };
    let started = Instant::now();
    let (report, ()) = tokio::join!(
        fixture.run_configured("think until stopped", cancel, |_config| {}),
        canceller
    );
    let elapsed = started.elapsed();

    assert_eq!(report.terminal_state, TerminalState::Cancelled);
    assert_eq!(report.reason_codes[0].code, "user_cancelled");
    assert_eq!(fixture.provider.call_count(), 1);
    assert!(
        elapsed < Duration::from_secs(60),
        "Stop is not held behind the request ceiling: {elapsed:?}"
    );
    fixture.cleanup();
}
