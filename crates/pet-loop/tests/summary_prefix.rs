//! A summary request reuses the conversation's stable system prefix and stays tool-free.
//!
//! Reusing the system prefix lets the summary ask read the cached head of the conversation
//! instead of opening a new cache domain. Tool declarations are deliberately not attached:
//! the request protocol has no way to declare tools for caching while forbidding the model
//! from calling them, so the summary request keeps its original no-tools permission.

use std::collections::VecDeque;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use pet_kernel::event::{Category, FinishReason};
use pet_kernel::ports::{
    BoxFut, CapabilityState, ModelCapabilities, ModelLimits, PermissionMode, Provider,
    ProviderError, ProviderOutcome, ProviderRequest, ProviderSink, Role, ToolCallDraft, Usage,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, RequestKind, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};
use serde_json::{json, Value};

const SESSION: &str = "session:summary-prefix";
const BRANCH: &str = "branch:summary-prefix";
const PROFILE: &str = "profile:summary-prefix";
const INSTANCE: &str = "instance:summary-prefix";

fn temp_root(label: &str) -> PathBuf {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-loop-summary-prefix-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

struct Scripted {
    limits: ModelLimits,
    steps: Mutex<VecDeque<ProviderOutcome>>,
    requests: Mutex<Vec<ProviderRequest>>,
    capabilities: ModelCapabilities,
}

impl Scripted {
    fn new(limits: ModelLimits, steps: Vec<ProviderOutcome>) -> Self {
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
        "provider:summary-prefix"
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
        let outcome = self
            .steps
            .lock()
            .expect("script")
            .pop_front()
            .expect("the script answers every request");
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

fn outcome(text: &str, tool_calls: Vec<ToolCallDraft>) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: if tool_calls.is_empty() {
            FinishReason::Stop
        } else {
            FinishReason::ToolUse
        },
        usage: Usage::reported(10, 5),
        text: text.to_string(),
        reasoning: String::new(),
        tool_calls,
        attempts: 1,
    }
}

fn text(answer: &str) -> ProviderOutcome {
    outcome(answer, Vec::new())
}

fn runner(store: Store, provider: Arc<Scripted>, workspace: &Path, root: &Path) -> TurnRunner {
    let policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(workspace), 1)
        .journal_root(&pet_kernel::paths::display_path(&root.join("store")));
    TurnRunner::new(
        store,
        provider,
        pet_tools::registry(workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: "provider:summary-prefix".to_string(),
            model_id: "model:summary-prefix".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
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

fn is_summary_request(request: &ProviderRequest) -> bool {
    request.messages.iter().any(|message| {
        message.role == Role::User && message.text.starts_with(pet_context::SUMMARY_REQUEST_RULE)
    })
}

/// Seeds two prior turns under a wide window so the narrow target turn has history to fold.
async fn seed_history(root: &Path, workspace: &Path, store: &Store) {
    let wide = ModelLimits::declared(131_072, 4_096).expect("wide limits");
    let prior_provider = Arc::new(Scripted::new(
        wide,
        vec![text("prior answer 0"), text("prior answer 1")],
    ));
    let prior_runner = runner(store.clone(), prior_provider, workspace, root);
    for turn in 0..2u64 {
        let content = format!("prior history {turn} {}", "h".repeat(50_000));
        prior_runner
            .run_turn(
                request_for(
                    store,
                    &format!("turn:prior-{turn}"),
                    &format!("submission:prior-{turn}"),
                    &content,
                ),
                control(CancelToken::new()),
            )
            .await
            .expect("the prior turn runs");
    }
}

fn summary_document(store: &Store) -> Value {
    let events = store.read_all_events(SESSION, BRANCH).expect("events");
    let compaction = events
        .iter()
        .find(|event| event.category == Category::ContextCompaction)
        .expect("the cut was recorded");
    let digest = compaction.payload["summaryRef"]["digest"]
        .as_str()
        .expect("summaryRef.digest");
    let bytes = store.get_blob(digest).expect("summary blob is readable");
    serde_json::from_slice(&bytes).expect("summary blob is JSON")
}

async fn drive_target(
    label: &str,
    summary_answer: ProviderOutcome,
) -> (
    Value,
    Arc<Scripted>,
    pet_loop::TurnReport,
    Vec<pet_kernel::event::EventEnvelope>,
) {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(root.join("store"), PROFILE, INSTANCE, 1))
        .expect("store opens");
    seed_history(&root, &workspace, &store).await;
    let before = store.read_all_events(SESSION, BRANCH).expect("events");

    let narrow = ModelLimits::declared(32_000, 400).expect("narrow limits");
    let provider = Arc::new(Scripted::new(
        narrow,
        vec![summary_answer, text("finished after the summary")],
    ));
    let runner = runner(store.clone(), provider.clone(), &workspace, &root);
    let report = runner
        .run_turn(
            request_for(
                &store,
                "turn:summary-prefix",
                "submission:summary-prefix",
                "finish the task",
            ),
            control(CancelToken::new()),
        )
        .await
        .expect("the target turn settles");
    let after = store.read_all_events(SESSION, BRANCH).expect("events");
    let document = summary_document(&store);
    let _ = std::fs::remove_dir_all(&root);
    (document, provider, report, after[before.len()..].to_vec())
}

/// The summary answer that should be adopted: one JSON object with the required key.
fn valid_summary_answer() -> ProviderOutcome {
    text(r#"{"unfinished":["finish the acceptance check"]}"#)
}

#[tokio::test(flavor = "multi_thread")]
async fn summary_request_reuses_the_system_prefix_and_keeps_tool_permissions() {
    let (document, provider, report, target_events) =
        drive_target("prefix", valid_summary_answer()).await;
    let requests = provider.requests();
    let summary_index = requests
        .iter()
        .position(is_summary_request)
        .expect("the summary request went out");
    let summary = &requests[summary_index];
    let round = requests
        .iter()
        .enumerate()
        .find(|(index, request)| *index != summary_index && !is_summary_request(request))
        .map(|(_, request)| request)
        .expect("the round request went out");

    assert_eq!(summary.messages.len(), 2, "{:#?}", summary.messages);
    assert_eq!(summary.messages[0].role, Role::System);
    assert_eq!(
        summary.messages[0].text, round.messages[0].text,
        "the summary starts with the same stable system prefix as the round"
    );
    assert_eq!(round.messages[0].role, Role::System);
    assert_eq!(summary.messages[1].role, Role::User);
    assert!(
        summary.messages[1]
            .text
            .starts_with(pet_context::SUMMARY_REQUEST_RULE),
        "the frozen material follows the system prefix"
    );

    let material = &summary.messages[1].text;
    let frozen = material
        .find("Frozen range of the conversation")
        .expect("the material names its frozen range");
    let prior = material
        .find("prior history 1")
        .expect("the folded history is quoted");
    let task = material
        .find("The task being worked on")
        .expect("the pinned task is stated");
    assert!(
        frozen < prior && prior < task,
        "the compressed material keeps its recorded order"
    );

    assert!(
        summary.tools.is_empty(),
        "the summary request offers no tools: {:#?}",
        summary.tools
    );
    assert!(
        !round.tools.is_empty(),
        "the round request attaches the turn's tool table"
    );

    let summary_row = report
        .request_usage
        .iter()
        .find(|row| row.request_kind == RequestKind::Compaction)
        .expect("the summary request has its own usage row");
    let composition = summary_row
        .context_composition
        .as_ref()
        .expect("the summary request states its composition");
    assert_eq!(
        composition.system_prompt_tokens,
        pet_context::estimate_tokens(&summary.messages[0].text),
        "the composition charges the reused system prefix"
    );
    assert_eq!(composition.tool_schema_tokens, 0);
    assert_eq!(
        composition.estimated_input_tokens,
        pet_context::message_tokens(&summary.messages),
        "the composition prices exactly the messages the summary sent"
    );

    let projection_events: Vec<_> = target_events
        .iter()
        .filter(|event| event.category == Category::ContextProjection)
        .collect();
    assert_eq!(
        projection_events.len(),
        1,
        "the summary request does not move the conversation's cache baseline"
    );
    assert!(
        !target_events
            .iter()
            .any(|event| matches!(event.category, Category::ToolCall | Category::ToolResult)),
        "the summary executed no tool"
    );
    assert_eq!(report.tool_executions, 0);

    assert_eq!(document["summarySource"], json!("model"));
}

#[tokio::test(flavor = "multi_thread")]
async fn a_summary_answer_that_proposes_tool_calls_is_not_adopted() {
    let (document, provider, report, target_events) = drive_target(
        "tool-call",
        outcome(
            r#"{"unfinished":["ignored tool call"]}"#,
            vec![ToolCallDraft {
                call_index: 0,
                tool_name: "fs.read".to_string(),
                arguments: json!({"path": "Cargo.toml"}),
            }],
        ),
    )
    .await;
    let requests = provider.requests();
    let summary = requests
        .iter()
        .find(|request| is_summary_request(request))
        .expect("the summary request went out");
    assert!(
        summary.tools.is_empty(),
        "the summary request offers no tools even when the provider proposes a call"
    );
    assert!(
        !target_events
            .iter()
            .any(|event| matches!(event.category, Category::ToolCall | Category::ToolResult)),
        "a tool call proposed by the summary answer is never dispatched"
    );
    assert_eq!(report.tool_executions, 0);

    assert_eq!(
        document["summarySource"],
        json!("mechanical"),
        "the proposed tool call rejects the summary answer"
    );
    let fallback = document["summaryFallback"]
        .as_str()
        .expect("the fallback states why");
    assert!(
        fallback.contains("tool"),
        "the fallback names the tool call: {fallback}"
    );
}
