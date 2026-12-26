//! A summary request that does not produce an adoptable answer never loses the cut.
//!
//! Every failure shape — empty reply, non-JSON, a refusal, a length-truncated answer, a
//! timeout, a cancellation — must leave the cut recorded with `summarySource = mechanical`,
//! `summaryFallback` naming the reason, and a non-empty mechanical summary in the blob.

use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use pet_kernel::event::{Category, FinishReason};
use pet_kernel::ports::{
    BoxFut, CapabilityState, ModelCapabilities, ModelLimits, PermissionMode, Provider,
    ProviderError, ProviderErrorClass, ProviderOutcome, ProviderRequest, ProviderSink, Role, Usage,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};
use serde_json::{json, Value};

const SESSION: &str = "session:summary-fallback";
const BRANCH: &str = "branch:summary-fallback";
const PROFILE: &str = "profile:summary-fallback";
const INSTANCE: &str = "instance:summary-fallback";

fn temp_root(label: &str) -> PathBuf {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-loop-summary-fallback-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

enum Step {
    Answer(ProviderOutcome),
    Error(ProviderError),
    Cancel(CancelToken),
    Pending,
}

struct Scripted {
    limits: ModelLimits,
    steps: Mutex<VecDeque<Step>>,
    requests: Mutex<Vec<ProviderRequest>>,
    capabilities: ModelCapabilities,
}

impl Scripted {
    fn new(limits: ModelLimits, steps: Vec<Step>) -> Self {
        Scripted {
            limits,
            steps: Mutex::new(steps.into()),
            requests: Mutex::new(Vec::new()),
            capabilities: ModelCapabilities::declared(
                limits,
                CapabilityState::Unsupported,
                CapabilityState::Supported,
                CapabilityState::Unknown,
            ),
        }
    }

    fn requests(&self) -> Vec<ProviderRequest> {
        self.requests.lock().expect("requests").clone()
    }
}

impl Provider for Scripted {
    fn provider_id(&self) -> &str {
        "provider:summary-fallback"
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
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.requests.lock().expect("requests").push(request);
        let step = self
            .steps
            .lock()
            .expect("script")
            .pop_front()
            .expect("the script answers every request");
        Box::pin(async move {
            match step {
                Step::Answer(outcome) => {
                    if !outcome.text.is_empty() {
                        sink.on_text(&outcome.text);
                    }
                    sink.on_usage(outcome.usage.clone());
                    Ok(outcome)
                }
                Step::Error(error) => Err(error),
                Step::Cancel(token) => {
                    token.cancel("user_stop", "test");
                    Err(ProviderError::cancelled())
                }
                Step::Pending => {
                    std::future::pending::<Result<ProviderOutcome, ProviderError>>().await
                }
            }
        })
    }
}

fn outcome(finish_reason: FinishReason, text: &str) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason,
        usage: Usage::reported(10, 5),
        text: text.to_string(),
        reasoning: String::new(),
        tool_calls: Vec::new(),
        attempts: 1,
    }
}

fn text(answer: &str) -> ProviderOutcome {
    outcome(FinishReason::Stop, answer)
}

fn runner(
    store: Store,
    provider: Arc<Scripted>,
    workspace: &Path,
    root: &Path,
    request_timeout_ms: u64,
) -> TurnRunner {
    let policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(workspace), 1)
        .journal_root(&pet_kernel::paths::display_path(&root.join("store")));
    TurnRunner::new(
        store,
        provider,
        pet_tools::registry(workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: "provider:summary-fallback".to_string(),
            model_id: "model:summary-fallback".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            request_timeout_ms,
            environment_tail: false,
            ..LoopConfig::default()
        },
    )
}

fn request_for(store: &Store, turn_id: &str, submission_id: &str, content: &str) -> TurnRequest {
    let payload = json!({ "text": content });
    let identity = Identity::new(
        PROFILE,
        INSTANCE,
        1,
        "backend:local-harness",
        SESSION,
        BRANCH,
    )
    .with_turn(turn_id);
    let dedup = DedupKey::from_identity(&identity, submission_id);
    let receipt_id = pet_store::derive_receipt_id(&dedup);
    let receipt = match store
        .accept_submission(&dedup, &payload, &receipt_id, None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("a fresh submission is accepted"),
    };
    TurnRequest {
        identity,
        submission_id: submission_id.to_string(),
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

fn control(cancel: CancelToken) -> TurnControl {
    TurnControl {
        cancel,
        display: Arc::new(pet_loop::NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    }
}

/// What the summary request should do in one subcase.
enum FailureMode {
    Empty,
    NonJson,
    Refused,
    Truncated,
    Timeout,
    Cancelled,
}

impl FailureMode {
    fn label(&self) -> &'static str {
        match self {
            FailureMode::Empty => "empty",
            FailureMode::NonJson => "non-json",
            FailureMode::Refused => "refused",
            FailureMode::Truncated => "truncated",
            FailureMode::Timeout => "timeout",
            FailureMode::Cancelled => "cancelled",
        }
    }

    fn expected_reason_fragment(&self) -> &'static str {
        match self {
            FailureMode::Empty | FailureMode::NonJson => "refused",
            FailureMode::Refused => "failed",
            FailureMode::Truncated => "cut off",
            FailureMode::Timeout => "ran out of time",
            FailureMode::Cancelled => "cancelled",
        }
    }

    fn needs_timeout(&self) -> bool {
        matches!(self, FailureMode::Timeout)
    }
}

fn is_summary_request(request: &ProviderRequest) -> bool {
    request.messages.iter().any(|message| {
        message.role == Role::User && message.text.starts_with(pet_context::SUMMARY_REQUEST_RULE)
    })
}

async fn run_mode(mode: FailureMode) {
    let label = mode.label();
    let root = temp_root(label);
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1))
        .expect("store opens");

    // Seed two large prior turns under a wide window so the target turn's 32k window has
    // history to fold (and the prior turns themselves fold nothing).
    let wide = ModelLimits::declared(131_072, 4_096).expect("wide limits");
    let prior_provider = Arc::new(Scripted::new(
        wide,
        vec![
            Step::Answer(text("prior answer 0")),
            Step::Answer(text("prior answer 1")),
        ],
    ));
    let prior_runner = runner(store.clone(), prior_provider, &workspace, &root, 0);
    for turn in 0..2u64 {
        let content = format!("prior history {turn} {}", "h".repeat(50_000));
        prior_runner
            .run_turn(
                request_for(
                    &store,
                    &format!("turn:prior-{turn}"),
                    &format!("submission:prior-{turn}"),
                    &content,
                ),
                control(CancelToken::new()),
            )
            .await
            .expect("the prior turn runs");
    }

    let cancel = CancelToken::new();
    let failure = match mode {
        FailureMode::Empty => Step::Answer(outcome(FinishReason::Stop, "")),
        FailureMode::NonJson => Step::Answer(text("this is not a JSON object")),
        FailureMode::Refused => Step::Error(ProviderError::new(
            ProviderErrorClass::RequestRejected,
            "the endpoint refused the summary request",
        )),
        FailureMode::Truncated => Step::Answer(outcome(
            FinishReason::Length,
            "{\"unfinished\":{\"half-adopted\":",
        )),
        FailureMode::Timeout => Step::Pending,
        FailureMode::Cancelled => Step::Cancel(cancel.clone()),
    };
    let narrow = ModelLimits::declared(32_000, 400).expect("narrow limits");
    let provider = Arc::new(Scripted::new(
        narrow,
        vec![
            failure,
            Step::Answer(text("finished after the mechanical summary")),
        ],
    ));
    let timeout_ms = if mode.needs_timeout() { 200 } else { 0 };
    let runner = runner(
        store.clone(),
        provider.clone(),
        &workspace,
        &root,
        timeout_ms,
    );
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:summary-failure",
                "submission:summary-failure",
                "finish the task",
            ),
            control(cancel),
        )
        .await
        .unwrap_or_else(|error| panic!("{label}: the turn settles: {error}"));
    let _ = report;

    let requests = provider.requests();
    assert!(
        requests.iter().any(is_summary_request),
        "{label}: a summary request really went out: {requests:#?}"
    );

    let events = store.read_all_events(SESSION, BRANCH).expect("events");
    let compactions: Vec<_> = events
        .iter()
        .filter(|event| event.category == Category::ContextCompaction)
        .collect();
    assert_eq!(
        compactions.len(),
        1,
        "{label}: the cut was recorded once: {:?}",
        events
            .iter()
            .filter(|event| event.category == Category::ContextFoldDeclined)
            .map(|event| event.payload.clone())
            .collect::<Vec<_>>()
    );
    let payload = &compactions[0].payload;
    let digest = payload["summaryRef"]["digest"]
        .as_str()
        .expect("summaryRef.digest");
    let bytes = store.get_blob(digest).expect("summary blob is readable");
    let document: Value = serde_json::from_slice(&bytes).expect("summary blob is JSON");
    assert_eq!(
        document["summarySource"],
        json!("mechanical"),
        "{label}: the summary stays mechanical: {document}"
    );
    let fallback = document["summaryFallback"]
        .as_str()
        .unwrap_or_else(|| panic!("{label}: summaryFallback must name the reason: {document}"));
    assert!(
        fallback.contains(mode.expected_reason_fragment()),
        "{label}: fallback {fallback:?} names the failure ({})",
        mode.expected_reason_fragment()
    );
    let summary = document["text"].as_str().expect("summary text is a string");
    assert!(
        !summary.trim().is_empty(),
        "{label}: the mechanical summary is never replaced with empty text"
    );
    assert!(
        summary.contains("earlier turn(s)"),
        "{label}: the mechanical summary carries the cut's counts: {summary}"
    );
    assert!(
        payload["summaryRef"]["preview"]
            .as_str()
            .is_some_and(|preview| !preview.trim().is_empty()),
        "{label}: the event preview is non-empty"
    );

    let _ = std::fs::remove_dir_all(&root);
}

#[tokio::test(flavor = "multi_thread")]
async fn summary_request_failures_keep_the_mechanical_summary_and_name_the_reason() {
    for mode in [
        FailureMode::Empty,
        FailureMode::NonJson,
        FailureMode::Refused,
        FailureMode::Truncated,
        FailureMode::Timeout,
        FailureMode::Cancelled,
    ] {
        run_mode(mode).await;
    }
}
