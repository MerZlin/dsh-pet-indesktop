//! Blob ownership on a real turn: the intent event's refs and the delivery's ref.
//!
//! Two facts are checked here, both about the bytes a turn writes and the record that names
//! them:
//!
//! * a normal UI turn whose submitted text is also the original text writes **one** blob for
//!   both `contentRef` and `userTextRef` — the same digest, one claim, not two — so nothing is
//!   left pinned after the intent event adopts it;
//! * the delivery's `contentRef` is readable through `blob.read`'s referenced read, which is the
//!   client's path: the record that kept the bytes after the claim ended is really there.

use std::path::PathBuf;
use std::sync::{Arc, Mutex};

use serde_json::json;

use pet_kernel::canonical::payload_digest;
use pet_kernel::event::Category;
use pet_kernel::ports::{
    AcceptanceReceipt, BoxFut, CapabilityState, FinishReason, ModelCapabilities, ModelLimits,
    PermissionMode, Provider, ProviderError, ProviderOutcome, ProviderRequest, ProviderSink,
    ToolCallDraft, Usage,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity, SourceKind};
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{ReferencedBlob, Store, StoreOptions};

fn temp_root(label: &str) -> PathBuf {
    let root = std::env::temp_dir().join(format!(
        "pet-loop-blob-ownership-{label}-{}-{}",
        std::process::id(),
        pet_kernel::time::now_epoch_millis()
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn open(root: &PathBuf) -> Store {
    Store::open(StoreOptions::new(root, "profile:own", "instance:own", 1)).expect("store opens")
}

fn identity(session: &str, turn: &str) -> Identity {
    Identity::new(
        "profile:own",
        "instance:own",
        1,
        "backend:local-harness",
        session,
        "branch:main",
    )
    .with_turn(turn)
}

fn accept(store: &Store, identity: &Identity, submission: &str, text: &str) -> AcceptanceReceipt {
    let payload = json!({ "text": text });
    let dedup = DedupKey::from_identity(identity, submission);
    match store
        .accept_submission(&dedup, &payload, "receipt:own", None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("unexpected conflict"),
    }
}

/// A provider that hands back one scripted outcome per request.
struct Scripted {
    limits: ModelLimits,
    script: Mutex<std::collections::VecDeque<ProviderOutcome>>,
}

impl Scripted {
    fn new(script: Vec<ProviderOutcome>) -> Arc<Self> {
        Arc::new(Scripted {
            limits: ModelLimits::declared(131_072, 4_096).expect("limits"),
            script: Mutex::new(script.into()),
        })
    }
}

impl Provider for Scripted {
    fn provider_id(&self) -> &str {
        "provider:own"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        Some(self.limits)
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        Some(ModelCapabilities::declared(
            self.limits,
            CapabilityState::Supported,
            CapabilityState::Supported,
            CapabilityState::Unknown,
        ))
    }

    fn stream<'a>(
        &'a self,
        _request: ProviderRequest,
        sink: &'a mut dyn ProviderSink,
        _cancel: CancelToken,
    ) -> BoxFut<'a, Result<ProviderOutcome, ProviderError>> {
        Box::pin(async move {
            let outcome = self
                .script
                .lock()
                .expect("script")
                .pop_front()
                .expect("the provider hands back one scripted outcome per request");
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

fn answer(text: &str) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::Stop,
        usage: Usage::reported(10, 5),
        text: text.to_string(),
        reasoning: String::new(),
        tool_calls: Vec::new(),
        attempts: 1,
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn a_normal_ui_turn_writes_the_original_text_once_and_its_delivery_ref_resolves() {
    let root = temp_root("normal-ui");
    let workspace = root.join("workspace");
    let store = open(&root);
    let turn_identity = identity("session:own", "turn:own");
    store
        .record_turn_start(&turn_identity, "turn:own", Some("submission:own"))
        .expect("turn start");
    let text = "read the note and say what it says";
    let receipt = accept(&store, &turn_identity, "submission:own", text);
    let request = TurnRequest {
        identity: turn_identity.clone(),
        submission_id: "submission:own".to_string(),
        receipt,
        payload_digest: payload_digest(&json!({ "text": text })).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: Some(SourceKind::Ui),
        host_system: None,
        content: text.to_string(),
        verification: None,
        attachments: Vec::new(),
    };
    let answer_text = "the note says to stay";
    let policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&workspace), 1)
        .journal_root(&pet_kernel::paths::display_path(&root.join("journal")));
    let runner = TurnRunner::new(
        store.clone(),
        Scripted::new(vec![answer(answer_text)]),
        pet_tools::registry(&workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: "provider:own".to_string(),
            model_id: "model:own".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            source_kind: SourceKind::Cli,
            ..LoopConfig::default()
        },
    );
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    // `Some(text)` is what a UI turn passes as the original: the text the user typed, even when
    // the request body adds framing of its own. Here they are the same bytes on purpose.
    let report = runner
        .run_turn_with_original(request, control, Some(text))
        .await
        .expect("turn runs");
    assert_eq!(report.answer, answer_text);

    let events = store
        .read_all_events("session:own", "branch:main")
        .expect("events");
    let intent = events
        .iter()
        .find(|event| {
            event.category == Category::UserIntent
                && event.payload["submissionId"] == "submission:own"
        })
        .expect("user intent");
    let content = intent.payload["contentRef"]["digest"]
        .as_str()
        .expect("contentRef digest");
    let user_text = intent.payload["userTextRef"]["digest"]
        .as_str()
        .expect("userTextRef digest");
    assert_eq!(
        content, user_text,
        "the same original text is one blob: contentRef and userTextRef name one digest"
    );
    assert!(
        intent.payload.get("committedTextRef").is_none(),
        "a plain UI turn has no application-committed text to name"
    );

    // The delivery record names the answer's bytes, and the client's referenced read reaches
    // them: the record — not a leftover claim — is what kept them after the append.
    let delivery = events
        .iter()
        .find(|event| event.category == Category::Delivery)
        .expect("delivery record");
    let delivery_digest = delivery.payload["contentRef"]["digest"]
        .as_str()
        .expect("delivery contentRef");
    match store
        .read_referenced_blob("profile:own", delivery_digest)
        .expect("referenced read")
    {
        ReferencedBlob::Bytes(bytes) => {
            assert_eq!(String::from_utf8(bytes).expect("utf-8"), answer_text)
        }
        ReferencedBlob::Unreferenced => panic!("the delivery record names these bytes"),
    }

    let _ = std::fs::remove_dir_all(&root);
}

/// A `plan.update` call lands a snapshot twice: once as the tool's own upload, once as the
/// revision-bearing bytes the record actually names. The record's `outputRef` has to reach the
/// **rewritten** bytes, and the raw upload's claim has to end when the rewrite replaces it — the
/// D4.5-A4 shape where the digest named bytes no record pointed at.
#[tokio::test(flavor = "multi_thread")]
async fn a_plan_update_records_the_rewritten_snapshot_and_it_reads_back() {
    let root = temp_root("plan-rewrite");
    let workspace = root.join("workspace");
    let store = open(&root);
    let turn_identity = identity("session:plan", "turn:plan");
    store
        .record_turn_start(&turn_identity, "turn:plan", Some("submission:plan"))
        .expect("turn start");
    let text = "keep the plan";
    let receipt = accept(&store, &turn_identity, "submission:plan", text);
    let request = TurnRequest {
        identity: turn_identity.clone(),
        submission_id: "submission:plan".to_string(),
        receipt,
        payload_digest: payload_digest(&json!({ "text": text })).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: Some(SourceKind::Ui),
        host_system: None,
        content: text.to_string(),
        verification: None,
        attachments: Vec::new(),
    };
    let plan_arguments = json!({
        "items": [{ "id": "a", "text": "write the report", "status": "pending" }],
        "deliveryChecks": [{
            "id": "D1",
            "requirement": "deliver report.md",
            "required": true,
            "status": "pending",
        }],
    });
    let script = vec![
        ProviderOutcome {
            finish_reason: FinishReason::ToolUse,
            usage: Usage::reported(10, 5),
            text: String::new(),
            reasoning: String::new(),
            tool_calls: vec![ToolCallDraft {
                call_index: 0,
                tool_name: "plan.update".to_string(),
                arguments: plan_arguments,
            }],
            attempts: 1,
        },
        ProviderOutcome {
            finish_reason: FinishReason::Stop,
            usage: Usage::reported(10, 5),
            text: "plan kept".to_string(),
            reasoning: String::new(),
            tool_calls: Vec::new(),
            attempts: 1,
        },
    ];
    let policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&workspace), 1)
        .journal_root(&pet_kernel::paths::display_path(&root.join("journal")));
    let runner = TurnRunner::new(
        store.clone(),
        Scripted::new(script),
        pet_tools::registry(&workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: "provider:own".to_string(),
            model_id: "model:own".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            source_kind: SourceKind::Cli,
            ..LoopConfig::default()
        },
    );
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    runner
        .run_turn_with_original(request, control, Some(text))
        .await
        .expect("turn runs");

    let events = store
        .read_all_events("session:plan", "branch:main")
        .expect("events");
    let result = events
        .iter()
        .find(|event| event.category == Category::ToolResult)
        .expect("tool result");
    let recorded = result.payload["outputRef"]["digest"]
        .as_str()
        .expect("outputRef digest");
    assert_eq!(
        result.payload["outputDigest"].as_str(),
        Some(recorded),
        "the result states the digest of the blob its outputRef names, taking it after the rewrite"
    );
    let revision = events
        .iter()
        .find(|event| event.category == Category::PlanRevision)
        .expect("plan revision");
    match store
        .read_referenced_blob("profile:own", recorded)
        .expect("referenced read")
    {
        ReferencedBlob::Bytes(bytes) => {
            let parsed = pet_tools::Plan::parse(&String::from_utf8(bytes).expect("utf-8"))
                .expect("the rewritten snapshot parses");
            assert_eq!(
                parsed.revision(),
                revision.payload["revision"].as_u64().expect("revision"),
                "the bytes the record names carry the revision the record states"
            );
        }
        ReferencedBlob::Unreferenced => panic!("the result record names these bytes"),
    }
    let _ = std::fs::remove_dir_all(&root);
}
