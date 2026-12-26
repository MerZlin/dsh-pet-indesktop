//! Tool-read images are admitted on the prompt they really add.
//!
//! The trailing `tool_media_tail` message is part of the request: its attribution text and
//! its message envelope are charged by every real send. Admission has to price that same
//! tail, not only the image payload estimate.

use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use pet_kernel::ports::{
    BoxFut, CapabilityState, ChatMessage, FinishReason, ModelCapabilities, ModelLimits,
    PermissionMode, Provider, ProviderError, ProviderOutcome, ProviderRequest, ProviderSink, Role,
    ToolCallDraft, Usage,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnRequest, TurnRunner, IMAGE_TOKEN_ESTIMATE,
};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};

const PNG: &[u8] = &[
    0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0x00, 0x00, 0x00, 0x0D, 0x49, 0x48, 0x44, 0x52,
    0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01, 0x08, 0x06, 0x00, 0x00, 0x00, 0x1F, 0x15, 0xC4,
    0x89, 0x00, 0x00, 0x00, 0x0A, 0x49, 0x44, 0x41, 0x54, 0x78, 0x9C, 0x63, 0x00, 0x01, 0x00, 0x00,
    0x05, 0x00, 0x01, 0x0D, 0x0A, 0x2D, 0xB4, 0x00, 0x00, 0x00, 0x00, 0x49, 0x45, 0x4E, 0x44, 0xAE,
    0x42, 0x60, 0x82,
];

const RESERVED_OUTPUT: u64 = 400;

struct Scripted {
    limits: ModelLimits,
    turns: Mutex<std::collections::VecDeque<ProviderOutcome>>,
    requests: Mutex<Vec<ProviderRequest>>,
}

impl Scripted {
    fn new(limits: ModelLimits, turns: Vec<ProviderOutcome>) -> Self {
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
        "provider:tool-media-admission"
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

struct Layout {
    root: PathBuf,
    workspace: PathBuf,
}

impl Layout {
    fn new(label: &str) -> Self {
        static NEXT: AtomicU64 = AtomicU64::new(0);
        let root = std::env::temp_dir().join(format!(
            "pet-loop-media-admission-{label}-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::SeqCst)
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        std::fs::write(workspace.join("tool.png"), PNG).expect("tool picture");
        Layout { root, workspace }
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

async fn run_window(
    layout: &Layout,
    store_label: &str,
    window: u64,
) -> (Vec<ProviderRequest>, pet_loop::TurnReport) {
    let store_dir = layout.root.join(format!("store-{store_label}"));
    let _ = std::fs::remove_dir_all(&store_dir);
    let store = Store::open(StoreOptions::new(
        store_dir,
        "profile:admission",
        "instance:admission",
        1,
    ))
    .expect("store opens");
    let limits = ModelLimits::declared(window, RESERVED_OUTPUT).expect("limits");
    let provider = Arc::new(Scripted::new(
        limits,
        vec![read_call("tool.png"), text("done")],
    ));
    let policy =
        PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&layout.workspace), 1)
            .journal_root(&pet_kernel::paths::display_path(
                &layout.root.join(format!("journal-{store_label}")),
            ));
    let runner = TurnRunner::new(
        store.clone(),
        provider.clone(),
        pet_tools::registry(&layout.workspace),
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: "provider:tool-media-admission".to_string(),
            model_id: "model:tool-media-admission".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        },
    );
    let content = "read tool.png and describe it";
    let payload = serde_json::json!({ "text": content });
    let identity = Identity::new(
        "profile:admission",
        "instance:admission",
        1,
        "backend:local-harness",
        "session:admission",
        "branch:admission",
    )
    .with_turn("turn:admission");
    let dedup = DedupKey::from_identity(&identity, "submission:admission");
    let receipt = match store
        .accept_submission(&dedup, &payload, "receipt:admission", None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("a fresh store admits the submission"),
    };
    let request = TurnRequest {
        identity: identity.clone(),
        submission_id: "submission:admission".to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: content.to_string(),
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
    (provider.requests(), report)
}

fn media_message(request: &ProviderRequest) -> ChatMessage {
    request
        .messages
        .iter()
        .find(|message| {
            message.role == Role::User
                && message
                    .text
                    .starts_with(pet_context::TOOL_MEDIA_MESSAGE_HEADER)
        })
        .cloned()
        .expect("the request carries the projected tool media message")
}

fn image_sources(request: &ProviderRequest) -> Vec<String> {
    request
        .messages
        .iter()
        .flat_map(|message| message.images.iter().map(|image| image.source.clone()))
        .collect()
}

fn tail_notice(request: &ProviderRequest) -> String {
    request
        .messages
        .iter()
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n")
}

#[tokio::test(flavor = "multi_thread")]
async fn tool_media_admission_prices_the_real_tail_text_and_envelope() {
    let layout = Layout::new("boundary");

    // Probe with a generous window: learn the assembly's own estimate and read the exact
    // trailing message the request carries for the tool picture.
    let (probe, probe_report) = run_window(&layout, "probe", 131_072).await;
    assert_eq!(
        probe.len(),
        2,
        "the probe round and answer: {:?}",
        probe_report.terminal_state
    );
    let probe_tail = media_message(&probe[1]);
    assert_eq!(probe_tail.role, Role::User);
    assert_eq!(probe_tail.images.len(), 1, "the probe sends the picture");
    let tail_tokens = pet_context::message_tokens(std::slice::from_ref(&probe_tail));
    let probe_row = &probe_report.request_usage[1];
    let composition = probe_row
        .context_composition
        .as_ref()
        .expect("the probe request states its composition");
    let base = composition
        .estimated_input_tokens
        .saturating_sub(composition.extra_tokens);

    // The probe's base includes the projected picture message's attribution text, envelope
    // and labelled image estimate, because `message_tokens` charges every image part.
    // Exactly enough room for that assembly plus the answer reserve: the picture is sent.
    let exact = base + RESERVED_OUTPUT;
    let (requests, report) = run_window(&layout, "exact", exact).await;
    assert_eq!(requests.len(), 2, "{:?}", report.reason_codes);
    assert_eq!(
        image_sources(&requests[1]).len(),
        1,
        "a room exactly the size of the real tail admits the picture: {}",
        tail_notice(&requests[1])
    );

    // Four tokens short — the envelope of the projected message. Counting the text alone
    // would admit it; the real request does not fit.
    let no_envelope = exact - pet_context::MESSAGE_ENVELOPE_TOKENS;
    let (requests, report) = run_window(&layout, "no-envelope", no_envelope).await;
    assert_eq!(requests.len(), 2, "{:?}", report.reason_codes);
    assert!(
        image_sources(&requests[1]).is_empty(),
        "the message envelope is part of what the tail costs: {}",
        tail_notice(&requests[1])
    );
    assert!(
        tail_notice(&requests[1]).contains("would not fit"),
        "the refusal is stated: {}",
        tail_notice(&requests[1])
    );

    // Enough for the image estimate alone but not for the attribution text: the picture is
    // refused, because the tail's text is what names where it came from.
    let no_attribution = base - tail_tokens + RESERVED_OUTPUT + IMAGE_TOKEN_ESTIMATE;
    let (requests, report) = run_window(&layout, "no-attribution", no_attribution).await;
    assert_eq!(requests.len(), 2, "{:?}", report.reason_codes);
    assert!(
        image_sources(&requests[1]).is_empty(),
        "the attribution text is part of what the tail costs: {}",
        tail_notice(&requests[1])
    );
    assert!(
        tail_notice(&requests[1]).contains("would not fit"),
        "the refusal is stated: {}",
        tail_notice(&requests[1])
    );

    layout.cleanup();
}
