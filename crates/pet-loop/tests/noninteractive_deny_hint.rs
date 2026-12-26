//! The visible refusal for an unattended approval request has to say what the model can do
//! instead of retrying the same call, and the other refusal reasons keep their exact text.

use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use pet_kernel::event::Category;
use pet_kernel::ports::{
    BoxFut, FinishReason, ModelLimits, PermissionMode, Provider, ProviderError, ProviderOutcome,
    ProviderRequest, ProviderSink, ToolCallDraft, Usage,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};
use serde_json::Value;

fn temp_root(label: &str) -> PathBuf {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-loop-noninteractive-hint-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

struct Scripted {
    turns: Mutex<std::collections::VecDeque<ProviderOutcome>>,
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
        "provider:noninteractive-hint"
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

fn script_for(tool_name: &str, arguments: Value) -> Vec<ProviderOutcome> {
    vec![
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
        },
        ProviderOutcome {
            finish_reason: FinishReason::Stop,
            usage: Usage::reported(10, 5),
            text: "done".to_string(),
            reasoning: String::new(),
            tool_calls: Vec::new(),
            attempts: 1,
        },
    ]
}

async fn refusal_for(
    label: &str,
    mode: PermissionMode,
    interactive: bool,
    ui_available: bool,
    tool_name: &str,
    arguments: Value,
) -> (Value, Value, Vec<Value>) {
    let root = temp_root(label);
    let workspace = root.join("workspace");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:noninteractive-hint",
        "instance:noninteractive-hint",
        1,
    ))
    .expect("store opens");
    let policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&workspace), 1)
        .journal_root(&pet_kernel::paths::display_path(&root.join("store")));
    let provider = Arc::new(Scripted::new(script_for(tool_name, arguments)));
    let runner = TurnRunner::new(
        store.clone(),
        provider,
        pet_tools::registry(&workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: "provider:noninteractive-hint".to_string(),
            model_id: "model:noninteractive-hint".to_string(),
            mode,
            interactive,
            ui_available,
            ..LoopConfig::default()
        },
    );
    let identity = Identity::new(
        "profile:noninteractive-hint",
        "instance:noninteractive-hint",
        1,
        "backend:local-harness",
        "session:noninteractive-hint",
        "branch:noninteractive-hint",
    )
    .with_turn("turn:noninteractive-hint");
    let payload = serde_json::json!({ "text": "run a script" });
    let dedup = DedupKey::from_identity(&identity, "submission:noninteractive-hint");
    let receipt = match store
        .accept_submission(&dedup, &payload, "receipt:noninteractive-hint", None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("fresh store admits the submission"),
    };
    let request = TurnRequest {
        identity,
        submission_id: "submission:noninteractive-hint".to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: "run a script".to_string(),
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
        .expect("the turn runs to a terminal");

    let payloads = |category: Category| -> Vec<Value> {
        store
            .read_all_events("session:noninteractive-hint", "branch:noninteractive-hint")
            .expect("read events")
            .iter()
            .filter(|event| event.category == category)
            .map(|event| event.payload.clone())
            .collect()
    };
    let operations = payloads(Category::ToolCall);
    let operation = operations
        .iter()
        .find(|payload| payload["toolName"] == tool_name)
        .and_then(|payload| payload["operationId"].as_str())
        .expect("the exec.run call is recorded")
        .to_string();
    let result = payloads(Category::ToolResult)
        .into_iter()
        .find(|payload| payload["operationId"] == operation)
        .expect("no tool_result for the exec.run call");
    let decision = payloads(Category::PermissionDecision)
        .into_iter()
        .find(|payload| payload["targetBinding"]["operationId"] == operation)
        .expect("no permission_decision for the exec.run call");
    let transitions = payloads(Category::OperationTransition);
    let _ = root;
    (decision, result, transitions)
}

#[tokio::test(flavor = "multi_thread")]
async fn noninteractive_default_deny_explains_the_safe_alternative() {
    let (decision, result, transitions) = refusal_for(
        "noninteractive",
        PermissionMode::NonInteractive,
        false,
        false,
        "exec.run",
        serde_json::json!({
            "program": "python",
            "args": ["-c", "print(1)"]
        }),
    )
    .await;

    assert_eq!(decision["decision"], "deny", "{decision}");
    assert_eq!(
        decision["decisionReason"], "noninteractive_default_deny",
        "{decision}"
    );
    assert!(
        !transitions
            .iter()
            .any(|payload| payload["toState"] == "started"),
        "the refused call must not reach started: {transitions:?}"
    );
    let summary = result["summary"].as_str().unwrap_or_default();
    assert!(
        summary
            .starts_with("Deny by policy (NoninteractiveDefaultDeny); no side effect was started"),
        "the existing refusal text stays the prefix: {summary:?}"
    );
    assert!(
        summary.contains("cannot approve it"),
        "the refusal has to say why approval cannot arrive here: {summary:?}"
    );
    assert!(
        summary.contains("if this run allows interpreters"),
        "the alternative has to be conditional on the run allowing interpreters: {summary:?}"
    );
    assert!(
        summary.contains("write the script into the workspace")
            && summary.contains("exec.run run that script file"),
        "the hint has to name the workspace script and exec.run: {summary:?}"
    );
    assert!(
        summary.contains("does not guarantee"),
        "the hint must not promise the script will be allowed: {summary:?}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn other_deny_reasons_keep_their_exact_refusal_text() {
    let (decision, result, _) = refusal_for(
        "no-ui",
        PermissionMode::Interactive,
        true,
        false,
        "exec.run",
        serde_json::json!({
            "program": "python",
            "args": ["-c", "print(1)"]
        }),
    )
    .await;

    assert_eq!(decision["decision"], "deny", "{decision}");
    assert_eq!(
        decision["decisionReason"], "no_ui_fail_closed",
        "{decision}"
    );
    assert_eq!(
        result["summary"], "Deny by policy (NoUiFailClosed); no side effect was started",
        "a different deny reason must keep its exact wording: {result}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn a_non_exec_noninteractive_deny_gets_no_script_hint() {
    let (decision, result, transitions) = refusal_for(
        "noninteractive-write",
        PermissionMode::NonInteractive,
        false,
        false,
        "fs.write",
        serde_json::json!({ "path": "note.txt", "content": "hello" }),
    )
    .await;

    assert_eq!(decision["decision"], "deny", "{decision}");
    assert_eq!(
        decision["decisionReason"], "noninteractive_default_deny",
        "{decision}"
    );
    assert!(
        !transitions
            .iter()
            .any(|payload| payload["toState"] == "started"),
        "the refused call must not reach started: {transitions:?}"
    );
    let summary = result["summary"].as_str().unwrap_or_default();
    assert_eq!(
        summary, "Deny by policy (NoninteractiveDefaultDeny); no side effect was started",
        "the script hint belongs to exec.run alone: {summary:?}"
    );
}
