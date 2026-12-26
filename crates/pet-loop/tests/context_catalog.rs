//! D6 is re-decided on **every** assembly, not only the turn's first.
//!
//! The regression this pins: the degradation used to be gated on `first_assembly`, on the
//! argument that the first assembly faces the largest window a turn will ever see. Folding
//! makes that false — the window is fixed but the history is not, and a prompt that grew
//! after the first request can leave fewer tokens than the answer the turn reserved. Decided
//! once, the later request was refused with its full declaration set still attached; the one
//! part of the prompt the turn could still give away was never reconsidered.
//!
//! The window here is sized from the registry's own declarations, so the scenario is stated
//! in terms of the thing under test: the first request fits with the full schemas and keeps
//! its reserved answer, and the second — the same prompt plus one tool round trip — does not.

use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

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

/// Room the window leaves beyond the full declarations: enough for the base prompt, the
/// environment line and the 400-token answer the first request reserves, and not enough for
/// the same request plus a tool round trip.
const WINDOW_SLACK: u64 = 2_400;

/// What one answer may hold, reserved out of the window before the prompt is measured.
const RESERVED_OUTPUT: u64 = 400;

fn temp_root(label: &str) -> PathBuf {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-loop-context-catalog-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

/// A provider that answers from a script and keeps every request it was handed.
struct Scripted {
    limits: ModelLimits,
    turns: Mutex<std::collections::VecDeque<ProviderOutcome>>,
    requests: Mutex<Vec<ProviderRequest>>,
}

impl Scripted {
    fn new(limits: ModelLimits, turns: Vec<ProviderOutcome>) -> Scripted {
        Scripted {
            limits,
            turns: Mutex::new(turns.into()),
            requests: Mutex::new(Vec::new()),
        }
    }

    fn requests(&self) -> Vec<ProviderRequest> {
        self.requests.lock().expect("requests").clone()
    }
}

impl Provider for Scripted {
    fn provider_id(&self) -> &str {
        "provider:context-catalog"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(self.limits)
    }

    fn stream<'a>(
        &'a self,
        request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        self.requests.lock().expect("requests").push(request);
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

fn read_call(path: &str) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(10, 5),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![ToolCallDraft {
            call_index: 0,
            tool_name: "fs.read".to_string(),
            arguments: serde_json::json!({ "path": path }),
        }],
        attempts: 1,
    }
}

fn system_text(request: &ProviderRequest) -> String {
    request
        .messages
        .iter()
        .filter(|message| message.role == pet_kernel::ports::Role::System)
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n")
}

#[tokio::test(flavor = "multi_thread")]
async fn a_later_assembly_re_decides_the_tool_catalog() {
    let root = temp_root("second-assembly");
    let workspace = root.join("workspace");
    let mut ledger = String::new();
    for line in 0..95 {
        ledger.push_str(&format!(
            "line {line:04}: the ledger this turn has to read back from disk\n"
        ));
    }
    assert!(
        ledger.len() > 5_000,
        "the round trip has to be big enough to break the window: {} bytes",
        ledger.len()
    );
    std::fs::write(workspace.join("ledger.txt"), &ledger).expect("seed the ledger");

    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:context-catalog",
        "instance:context-catalog",
        1,
    ))
    .expect("store opens");
    let tools = pet_tools::registry(&workspace);
    // The full set is what the first request carries, so the window is stated against it.
    let full_tokens = pet_context::estimate_tokens(
        &serde_json::to_string(&tools.declarations()).expect("the declarations serialize"),
    );
    let limits =
        ModelLimits::declared(full_tokens + WINDOW_SLACK, RESERVED_OUTPUT).expect("limits");
    let provider = Arc::new(Scripted::new(
        limits,
        vec![read_call("ledger.txt"), text("the ledger was read")],
    ));
    let policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&workspace), 1)
        .journal_root(&pet_kernel::paths::display_path(&root.join("store")));
    let runner = TurnRunner::new(
        store.clone(),
        provider.clone(),
        tools,
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: "provider:context-catalog".to_string(),
            model_id: "model:context-catalog".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        },
    );

    let payload = serde_json::json!({ "text": "read ledger.txt and tell me what it says" });
    let identity = Identity::new(
        "profile:context-catalog",
        "instance:context-catalog",
        1,
        "backend:local-harness",
        "session:context-catalog",
        "branch:context-catalog",
    )
    .with_turn("turn:context-catalog");
    let dedup = DedupKey::from_identity(&identity, "submission:context-catalog");
    let receipt = match store
        .accept_submission(&dedup, &payload, "receipt:context-catalog", None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("a fresh store admits the submission"),
    };
    let request = TurnRequest {
        identity: identity.clone(),
        submission_id: "submission:context-catalog".to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: "read ledger.txt and tell me what it says".to_string(),
        verification: None,
        attachments: Vec::new(),
    };
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    let report = runner
        .run_turn(request, control)
        .await
        .expect("the turn runs");

    let requests = provider.requests();
    assert_eq!(
        requests.len(),
        2,
        "the tool's own output has to reach a second request: {:?} {:?}",
        report.terminal_state,
        report.reason_codes
    );
    let first = system_text(&requests[0]);
    assert!(
        !first.contains("toolCatalogDegraded"),
        "the turn's first assembly fits with the full schemas, which is the premise of this \
         test: {first}"
    );
    let second = system_text(&requests[1]);
    assert!(
        second.contains("toolCatalogDegraded: true"),
        "the second assembly measured a prompt that no longer leaves its reserved answer, so \
         the declarations — the one part of the prompt this turn chooses — have to give way \
         in that same assembly: {second}"
    );
    assert!(
        requests[1].tools.len() == requests[0].tools.len(),
        "every tool stays offered; only the parameter schemas give way: {} against {}",
        requests[1].tools.len(),
        requests[0].tools.len()
    );
    let _ = std::fs::remove_dir_all(&root);
}
