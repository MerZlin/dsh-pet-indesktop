//! C6: an expired approval is not a policy denial. The model may rework the step,
//! but every call that needs approval must ask again; a real Deny still blocks.

use std::collections::VecDeque;
use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use pet_kernel::event::{Category, RespondedBy, TerminalState};
use pet_kernel::ports::{
    BoxFut, FinishReason, ModelLimits, PermissionMode, Provider, ProviderError, ProviderOutcome,
    ProviderRequest, ProviderSink, ToolCallDraft, Usage,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalBroker, ApprovalDecision, ApprovalReply, ApprovalRequest, LoopConfig, ProcessVerifier,
    SharedSteering, TurnControl, TurnReport, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};
use serde_json::{json, Value};

fn temp_root(label: &str) -> PathBuf {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-loop-approval-expiry-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

struct Scripted {
    turns: Mutex<VecDeque<ProviderOutcome>>,
}

impl Scripted {
    fn new(turns: Vec<ProviderOutcome>) -> Scripted {
        Scripted {
            turns: Mutex::new(turns.into()),
        }
    }
}

impl Provider for Scripted {
    fn provider_id(&self) -> &str {
        "provider:approval-expiry"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(ModelLimits::declared(131_072, 8_192).expect("limits"))
    }

    fn stream<'a>(
        &'a self,
        _request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            let outcome = self
                .turns
                .lock()
                .expect("script")
                .pop_front()
                .expect("the script answers every request");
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

struct CountingBroker {
    decisions: Mutex<VecDeque<ApprovalDecision>>,
    answered: AtomicU64,
}

impl CountingBroker {
    fn new(decisions: Vec<ApprovalDecision>) -> CountingBroker {
        CountingBroker {
            decisions: Mutex::new(decisions.into()),
            answered: AtomicU64::new(0),
        }
    }

    fn answered(&self) -> u64 {
        self.answered.load(Ordering::SeqCst)
    }
}

impl ApprovalBroker for CountingBroker {
    fn request<'a>(&'a self, _request: ApprovalRequest) -> BoxFut<'a, ApprovalReply> {
        Box::pin(async move {
            let decision = self
                .decisions
                .lock()
                .expect("decisions")
                .pop_front()
                .expect("an approval decision for every request");
            self.answered.fetch_add(1, Ordering::SeqCst);
            ApprovalReply {
                reason: None,
                responder_connection_id: None,
                decision,
                responded_at: pet_kernel::time::now_rfc3339_millis(),
                responded_by: match decision {
                    ApprovalDecision::Expired | ApprovalDecision::Cancelled => {
                        RespondedBy::SystemTimeout
                    }
                    _ => RespondedBy::User,
                },
            }
        })
    }
}

fn tool_round(tool_name: &str, arguments: Value) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(10, 5),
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

struct Outcome {
    report: TurnReport,
    broker: Arc<CountingBroker>,
    store: Store,
}

async fn run_turn(
    root: PathBuf,
    decisions: Vec<ApprovalDecision>,
    script: Vec<ProviderOutcome>,
) -> Outcome {
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:approval-expiry",
        "instance:approval-expiry",
        1,
    ))
    .expect("store opens");
    let policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&workspace), 1)
        .journal_root(&pet_kernel::paths::display_path(&root.join("store")));
    let provider = Arc::new(Scripted::new(script));
    let runner = TurnRunner::new(
        store.clone(),
        provider,
        pet_tools::registry(&workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: "provider:approval-expiry".to_string(),
            model_id: "model:approval-expiry".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        },
    );
    let identity = Identity::new(
        "profile:approval-expiry",
        "instance:approval-expiry",
        1,
        "backend:local-harness",
        "session:approval-expiry",
        "branch:approval-expiry",
    )
    .with_turn("turn:approval-expiry");
    let payload = json!({ "text": "write the file" });
    let dedup = DedupKey::from_identity(&identity, "submission:approval-expiry");
    let receipt = match store
        .accept_submission(&dedup, &payload, "receipt:approval-expiry", None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("fresh store admits the submission"),
    };
    let request = TurnRequest {
        identity,
        submission_id: "submission:approval-expiry".to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: "write the file".to_string(),
        verification: None,
        attachments: Vec::new(),
    };
    let broker = Arc::new(CountingBroker::new(decisions));
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: broker.clone(),
        steering: Arc::new(SharedSteering::new()),
    };
    let report = runner
        .run_turn(request, control)
        .await
        .expect("the turn runs to a terminal");
    Outcome {
        report,
        broker,
        store,
    }
}

fn payloads(store: &Store, category: Category) -> Vec<Value> {
    store
        .read_all_events("session:approval-expiry", "branch:approval-expiry")
        .expect("read events")
        .iter()
        .filter(|event| event.category == category)
        .map(|event| event.payload.clone())
        .collect()
}

#[tokio::test(flavor = "multi_thread")]
async fn expired_approval_allows_rework_and_asks_again() {
    let root = temp_root("expired-rework");
    let file = root.join("workspace").join("reworked.txt");
    let write = tool_round(
        "fs.write",
        json!({
            "path": pet_kernel::paths::display_path(&file),
            "content": "reworked",
        }),
    );
    let outcome = run_turn(
        root,
        vec![ApprovalDecision::Expired, ApprovalDecision::Allow],
        vec![write.clone(), write, text("done")],
    )
    .await;

    assert_eq!(
        outcome.broker.answered(),
        2,
        "the retried call must ask for a fresh approval instead of reusing the expired one"
    );
    assert_eq!(
        std::fs::read_to_string(&file).ok().as_deref(),
        Some("reworked"),
        "the retried call runs once a fresh approval is granted"
    );
    assert_eq!(outcome.report.tool_executions, 1);
    assert_eq!(
        outcome.report.terminal_state,
        TerminalState::DeliveredUnverified,
        "an expired approval must not permanently block the delivered answer: {:?}",
        outcome.report.reason_codes
    );
    assert_eq!(outcome.report.answer, "done");

    let calls = payloads(&outcome.store, Category::ToolCall);
    assert_eq!(calls.len(), 2, "the model retried the step: {calls:?}");
    let first_operation = calls[0]["operationId"].as_str().expect("operation id");
    let transitions = payloads(&outcome.store, Category::OperationTransition);
    assert!(
        !transitions
            .iter()
            .any(|payload| payload["operationId"] == first_operation
                && payload["toState"] == "started"),
        "the expired call must not start its side effect: {transitions:?}"
    );

    let results = payloads(&outcome.store, Category::ToolResult);
    let first_result = results
        .iter()
        .find(|payload| payload["operationId"] == first_operation)
        .expect("result for the expired call");
    assert_eq!(first_result["outcome"], "not_started");
    assert_eq!(first_result["errorClass"], "permission_denied");
    let summary = first_result["summary"].as_str().unwrap_or_default();
    assert!(
        summary.contains("expired"),
        "the model is told the approval expired rather than reading a policy denial: {summary:?}"
    );
    assert!(
        !summary.contains("Deny by policy"),
        "expiry must not be reported as a policy denial: {summary:?}"
    );

    let decisions = payloads(&outcome.store, Category::PermissionDecision);
    assert_eq!(decisions.len(), 2, "{decisions:?}");
    assert_eq!(decisions[0]["approval"]["responseKind"], "expired");
    assert_eq!(decisions[1]["approval"]["responseKind"], "approved");
}

#[tokio::test(flavor = "multi_thread")]
async fn denied_approval_still_blocks() {
    let root = temp_root("denied-blocks");
    let file = root.join("workspace").join("denied.txt");
    let write = tool_round(
        "fs.write",
        json!({
            "path": pet_kernel::paths::display_path(&file),
            "content": "should not exist",
        }),
    );
    let outcome = run_turn(
        root,
        vec![ApprovalDecision::Deny, ApprovalDecision::Allow],
        vec![write.clone(), write, text("done")],
    )
    .await;

    assert_eq!(
        outcome.broker.answered(),
        2,
        "each attempt asks again; a denial issues no grant"
    );
    assert_eq!(
        std::fs::read_to_string(&file).ok().as_deref(),
        Some("should not exist")
    );
    assert_eq!(
        outcome.report.terminal_state,
        TerminalState::Failed,
        "a real Deny stays a policy refusal and blocks the turn from delivering: {:?}",
        outcome.report.reason_codes
    );
    let results = payloads(&outcome.store, Category::ToolResult);
    let denied = results
        .iter()
        .find(|payload| payload["outcome"] == "not_started")
        .expect("the denied result is recorded as not_started");
    assert_eq!(denied["errorClass"], "permission_denied");
    let summary = denied["summary"].as_str().unwrap_or_default();
    assert!(
        !summary.contains("expired"),
        "a real Deny must not be relabelled as expiry: {summary:?}"
    );
}
