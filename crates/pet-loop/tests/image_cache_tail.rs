//! A picture a tool reads travels on its own trailing user message.
//!
//! The user message that asked for the work — and the attachments the submission carried
//! with it — are the cached prefix. Rebuilding that message with a tool's image on every
//! round invalidates the prompt cache from the ask onwards. These tests pin the split: the
//! original ask and its attachments stay byte-for-byte the same, and every picture a tool
//! read arrives once, in order, on a new trailing user message that names its operation and
//! path.

use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use pet_kernel::event::{
    Category, EffectClass, ErrorClass, Outcome, RiskLevel, TargetKind, VersionState,
};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, CapabilityState, ChatMessage, FinishReason, ModelCapabilities,
    ModelLimits, PermissionMode, PreparedCall, Provider, ProviderError, ProviderErrorClass,
    ProviderOutcome, ProviderRequest, ProviderSink, RecheckOutcome, Role, Tool, ToolCallDraft,
    ToolContext, ToolDescriptor, ToolError, ToolExecution, ToolMediaFact, ToolRegistry, Usage,
    TOOL_MEDIA_KEY, VISION_BASIS_NATIVE,
};
use pet_kernel::ToolTarget;
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, AttachmentKind, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnAttachment, TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};

/// A real 1×1 PNG: the bytes both the submission and the tool read.
const PNG: &[u8] = &[
    0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0x00, 0x00, 0x00, 0x0D, 0x49, 0x48, 0x44, 0x52,
    0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01, 0x08, 0x06, 0x00, 0x00, 0x00, 0x1F, 0x15, 0xC4,
    0x89, 0x00, 0x00, 0x00, 0x0A, 0x49, 0x44, 0x41, 0x54, 0x78, 0x9C, 0x63, 0x00, 0x01, 0x00, 0x00,
    0x05, 0x00, 0x01, 0x0D, 0x0A, 0x2D, 0xB4, 0x00, 0x00, 0x00, 0x00, 0x49, 0x45, 0x4E, 0x44, 0xAE,
    0x42, 0x60, 0x82,
];

fn temp_root(label: &str) -> PathBuf {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-loop-image-cache-{label}-{}-{:04}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

struct Scripted {
    limits: ModelLimits,
    turns: Mutex<std::collections::VecDeque<Result<ProviderOutcome, ProviderError>>>,
    requests: Mutex<Vec<ProviderRequest>>,
    capabilities: ModelCapabilities,
}

impl Scripted {
    fn with_steps(
        limits: ModelLimits,
        turns: Vec<Result<ProviderOutcome, ProviderError>>,
        image_input: CapabilityState,
    ) -> Self {
        Scripted {
            limits,
            turns: Mutex::new(turns.into()),
            requests: Mutex::new(Vec::new()),
            capabilities: ModelCapabilities::declared(
                limits,
                image_input,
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
        "provider:image-cache"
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
        Box::pin(async move {
            let step = self
                .turns
                .lock()
                .expect("script")
                .pop_front()
                .expect("the script answers every request");
            let outcome = step?;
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

fn read_calls(paths: &[&str]) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(10, 5),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: paths
            .iter()
            .enumerate()
            .map(|(index, path)| ToolCallDraft {
                call_index: index as u32,
                tool_name: "fs.read".to_string(),
                arguments: serde_json::json!({ "path": path }),
            })
            .collect(),
        attempts: 1,
    }
}

fn cut_off(answer: &str) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::Length,
        usage: Usage::reported(10, 5),
        text: answer.to_string(),
        reasoning: String::new(),
        tool_calls: Vec::new(),
        attempts: 1,
    }
}

fn outcome_with(
    finish_reason: FinishReason,
    text: &str,
    reasoning: &str,
    tool_calls: Vec<ToolCallDraft>,
) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason,
        usage: Usage::reported(10, 5),
        text: text.to_string(),
        reasoning: reasoning.to_string(),
        tool_calls,
        attempts: 1,
    }
}

fn attachment(path: &str) -> TurnAttachment {
    TurnAttachment {
        kind: AttachmentKind::Image,
        path: path.to_string(),
        bytes: PNG.len() as u64,
        sha256: Some(pet_kernel::canonical::sha256_digest(PNG)),
    }
}

fn media_fact(source: &str) -> ToolMediaFact {
    let sha256 = pet_kernel::canonical::sha256_digest(PNG);
    ToolMediaFact {
        kind: "image".to_string(),
        source: source.to_string(),
        mime: "image/png".to_string(),
        sha256: sha256.clone(),
        bytes: PNG.len() as u64,
        wire_sha256: Some(sha256),
        wire_bytes: Some(PNG.len() as u64),
        data_base64: Some(pet_kernel::base64::encode(PNG)),
        reason: None,
        wire_width: Some(1),
        wire_height: Some(1),
        reencode: None,
        vision_basis: VISION_BASIS_NATIVE.to_string(),
    }
}

/// A registered read tool that reports the same picture twice in its structured details.
struct MediaProbe {
    outcome: Outcome,
}

impl Tool for MediaProbe {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "media.probe".to_string(),
            implementation_version: "1".to_string(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: 5_000,
            max_output_bytes: 4_096,
            approval_requirement: ApprovalRequirement::None,
            description: "reports tool-read media facts for a test".to_string(),
            parameters: serde_json::json!({"type": "object"}),
        }
    }

    fn prepare(
        &self,
        arguments: &serde_json::Value,
        ctx: &ToolContext,
    ) -> Result<PreparedCall, ToolError> {
        let operation_id = ctx
            .identity
            .operation_id
            .clone()
            .ok_or_else(|| ToolError::invalid_input("operation id is bound"))?;
        Ok(PreparedCall {
            operation_id,
            tool_name: "media.probe".to_string(),
            tool_implementation_version: "1".to_string(),
            arguments: arguments.clone(),
            arguments_digest: pet_kernel::canonical::payload_digest(arguments)
                .map_err(|error| ToolError::invalid_input(error.to_string()))?,
            target: ToolTarget {
                target_kind: TargetKind::Unknown,
                normalized_target: Some("probe:media".to_string()),
                version_state: Some(VersionState::Unknown),
                target_version: None,
            },
            observation: None,
            exec: None,
            question: None,
        })
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        _prepared: &'a PreparedCall,
        _ctx: ToolContext,
        _cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        let fact = media_fact("tool.png");
        let details = serde_json::json!({ TOOL_MEDIA_KEY: [fact.clone(), fact] });
        let outcome = self.outcome;
        Box::pin(async move {
            if outcome == Outcome::OutcomeUnknown {
                ToolExecution {
                    outcome,
                    summary: "the media probe's end is unknown".to_string(),
                    output: None,
                    output_digest: None,
                    exit_code: None,
                    error_class: Some(ErrorClass::Unknown),
                    truncated: false,
                    execution_quiescent: false,
                    side_effect_started: true,
                    details: Some(details),
                }
            } else {
                ToolExecution {
                    outcome,
                    summary: "read tool.png".to_string(),
                    output: None,
                    output_digest: None,
                    exit_code: None,
                    error_class: None,
                    truncated: false,
                    execution_quiescent: true,
                    side_effect_started: false,
                    details: Some(details),
                }
            }
        })
    }
}

fn probe_calls(count: u32) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(10, 5),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: (0..count)
            .map(|index| ToolCallDraft {
                call_index: index,
                tool_name: "media.probe".to_string(),
                arguments: serde_json::json!({}),
            })
            .collect(),
        attempts: 1,
    }
}

/// A registered tool that reports one sendable picture and one picture with no wire
/// digest in the same operation. The second can never travel, even though the operation's
/// first picture does.
struct MixedMediaProbe;

impl Tool for MixedMediaProbe {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "media.multi".to_string(),
            implementation_version: "1".to_string(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: 5_000,
            max_output_bytes: 4_096,
            approval_requirement: ApprovalRequirement::None,
            description: "reports one sendable and one unsendable media fact".to_string(),
            parameters: serde_json::json!({"type": "object"}),
        }
    }

    fn prepare(
        &self,
        arguments: &serde_json::Value,
        ctx: &ToolContext,
    ) -> Result<PreparedCall, ToolError> {
        let operation_id = ctx
            .identity
            .operation_id
            .clone()
            .ok_or_else(|| ToolError::invalid_input("operation id is bound"))?;
        Ok(PreparedCall {
            operation_id,
            tool_name: "media.multi".to_string(),
            tool_implementation_version: "1".to_string(),
            arguments: arguments.clone(),
            arguments_digest: pet_kernel::canonical::payload_digest(arguments)
                .map_err(|error| ToolError::invalid_input(error.to_string()))?,
            target: ToolTarget {
                target_kind: TargetKind::Unknown,
                normalized_target: Some("probe:multi".to_string()),
                version_state: Some(VersionState::Unknown),
                target_version: None,
            },
            observation: None,
            exec: None,
            question: None,
        })
    }

    fn recheck(
        &self,
        _prepared: &PreparedCall,
        _ctx: &ToolContext,
    ) -> Result<RecheckOutcome, ToolError> {
        Ok(RecheckOutcome::proceed())
    }

    fn execute<'a>(
        &'a self,
        _prepared: &'a PreparedCall,
        _ctx: ToolContext,
        _cancel: CancelToken,
    ) -> BoxFut<'a, ToolExecution> {
        let mut unsendable = media_fact("nosend.png");
        unsendable.wire_sha256 = None;
        unsendable.wire_bytes = None;
        let details = serde_json::json!({ TOOL_MEDIA_KEY: [media_fact("tool.png"), unsendable] });
        Box::pin(async move {
            ToolExecution {
                outcome: Outcome::Succeeded,
                summary: "read mixed media".to_string(),
                output: None,
                output_digest: None,
                exit_code: None,
                error_class: None,
                truncated: false,
                execution_quiescent: true,
                side_effect_started: false,
                details: Some(details),
            }
        })
    }
}

fn mixed_probe_call() -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(10, 5),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![ToolCallDraft {
            call_index: 0,
            tool_name: "media.multi".to_string(),
            arguments: serde_json::json!({}),
        }],
        attempts: 1,
    }
}

fn notice_line<'a>(text: &'a str, needle: &str) -> &'a str {
    text.lines()
        .find(|line| line.contains(needle))
        .unwrap_or_else(|| panic!("no notice line mentions {needle}: {text}"))
}

async fn run(
    label: &str,
    content: &str,
    attachments: Vec<TurnAttachment>,
    turns: Vec<ProviderOutcome>,
    image_input: CapabilityState,
    before_run: impl FnOnce(&std::path::Path),
) -> (Vec<ProviderRequest>, pet_loop::TurnReport) {
    let (requests, report, _) = run_with(
        label,
        content,
        attachments,
        turns,
        image_input,
        before_run,
        |_| {},
    )
    .await;
    (requests, report)
}

async fn run_with(
    label: &str,
    content: &str,
    attachments: Vec<TurnAttachment>,
    turns: Vec<ProviderOutcome>,
    image_input: CapabilityState,
    before_run: impl FnOnce(&std::path::Path),
    register: impl FnOnce(&mut ToolRegistry),
) -> (
    Vec<ProviderRequest>,
    pet_loop::TurnReport,
    Vec<serde_json::Value>,
) {
    run_script_with(
        label,
        content,
        attachments,
        ScriptRun {
            limits: ModelLimits::declared(131_072, 4_096).expect("limits"),
            turns: turns.into_iter().map(Ok).collect(),
            image_input,
        },
        before_run,
        register,
    )
    .await
}

struct ScriptRun {
    limits: ModelLimits,
    turns: Vec<Result<ProviderOutcome, ProviderError>>,
    image_input: CapabilityState,
}

async fn run_script_with(
    label: &str,
    content: &str,
    attachments: Vec<TurnAttachment>,
    script: ScriptRun,
    before_run: impl FnOnce(&std::path::Path),
    register: impl FnOnce(&mut ToolRegistry),
) -> (
    Vec<ProviderRequest>,
    pet_loop::TurnReport,
    Vec<serde_json::Value>,
) {
    let ScriptRun {
        limits,
        turns,
        image_input,
    } = script;
    let root = temp_root(label);
    let workspace = root.join("workspace");
    std::fs::write(workspace.join("ask.png"), PNG).expect("attachment on disk");
    std::fs::write(workspace.join("tool.png"), PNG).expect("tool picture on disk");
    std::fs::write(workspace.join("other.png"), PNG).expect("second tool picture on disk");
    std::fs::write(workspace.join("notes.txt"), "plain text notes\n").expect("text on disk");
    before_run(&workspace);

    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:image-cache",
        "instance:image-cache",
        1,
    ))
    .expect("store opens");
    let mut tools = pet_tools::registry(&workspace);
    register(&mut tools);
    let provider = Arc::new(Scripted::with_steps(limits, turns, image_input));
    let policy = PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&workspace), 1)
        .journal_root(&pet_kernel::paths::display_path(&root.join("store")));
    let runner = TurnRunner::new(
        store.clone(),
        provider.clone(),
        tools,
        policy,
        Arc::new(ProcessVerifier::new()),
        LoopConfig {
            provider_id: "provider:image-cache".to_string(),
            model_id: "model:image-cache".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            // This fixture deliberately fills the window to test image admission; keep the
            // proactive 80% fold from rewriting history before the image decision under test.
            context_threshold_permille: 1000,
            ..LoopConfig::default()
        },
    );
    let payload = serde_json::json!({ "text": content });
    let identity = Identity::new(
        "profile:image-cache",
        "instance:image-cache",
        1,
        "backend:local-harness",
        "session:image-cache",
        "branch:image-cache",
    )
    .with_turn("turn:image-cache");
    let dedup = DedupKey::from_identity(&identity, "submission:image-cache");
    let receipt = match store
        .accept_submission(&dedup, &payload, "receipt:image-cache", None)
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("a fresh store admits the submission"),
    };
    let request = TurnRequest {
        identity: identity.clone(),
        submission_id: "submission:image-cache".to_string(),
        receipt,
        payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
        intent_kind: pet_kernel::IntentKind::UserMessage,
        source_kind: None,
        host_system: None,
        content: content.to_string(),
        verification: None,
        attachments,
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
    let results = store
        .read_all_events("session:image-cache", "branch:image-cache")
        .expect("read events")
        .into_iter()
        .filter(|event| event.category == Category::ToolResult)
        .map(|event| event.payload)
        .collect();
    let _ = std::fs::remove_dir_all(&root);
    (requests, report, results)
}

fn ask_message(request: &ProviderRequest, content: &str) -> (usize, ChatMessage) {
    request
        .messages
        .iter()
        .enumerate()
        .find(|(_, message)| message.role == Role::User && message.text.contains(content))
        .map(|(index, message)| (index, message.clone()))
        .unwrap_or_else(|| panic!("the ask message is in the request: {:#?}", request.messages))
}

fn all_image_sources(request: &ProviderRequest) -> Vec<String> {
    request
        .messages
        .iter()
        .flat_map(|message| message.images.iter().map(|image| image.source.clone()))
        .collect()
}

fn media_messages(request: &ProviderRequest) -> Vec<&ChatMessage> {
    request
        .messages
        .iter()
        .filter(|message| {
            message.role == Role::User
                && message
                    .text
                    .starts_with(pet_context::TOOL_MEDIA_MESSAGE_HEADER)
        })
        .collect()
}

fn media_message(request: &ProviderRequest) -> &ChatMessage {
    let mut messages = media_messages(request);
    assert_eq!(
        messages.len(),
        1,
        "the request carries one projected tool-media message: {:#?}",
        request.messages
    );
    messages.remove(0)
}

#[tokio::test(flavor = "multi_thread")]
async fn original_user_message_and_attachment_stay_unchanged_after_a_tool_read() {
    let content = "compare the attached picture with tool.png";
    let (requests, report) = run(
        "original-stable",
        content,
        vec![attachment("ask.png")],
        vec![read_calls(&["tool.png"]), text("done")],
        CapabilityState::Supported,
        |_| {},
    )
    .await;
    assert_eq!(
        requests.len(),
        2,
        "the read round must reach a second request: {report:?}"
    );
    assert_eq!(report.images.len(), 1, "{report:?}");
    assert!(
        report.images[0].sent,
        "the provider answered the request carrying the attachment: {:?}",
        report.images
    );
    assert_eq!(report.images[0].reason, "", "{:?}", report.images);

    let (ask_index_first, ask_first) = ask_message(&requests[0], content);
    let (ask_index_second, ask_second) = ask_message(&requests[1], content);
    assert_eq!(
        ask_index_first, ask_index_second,
        "the original ask keeps its position in the history"
    );
    assert_eq!(
        ask_first, ask_second,
        "the original user message, text and attachments, must be byte-for-byte unchanged \
         after a tool read"
    );
    assert_eq!(
        ask_second
            .images
            .iter()
            .map(|image| image.source.as_str())
            .collect::<Vec<_>>(),
        vec!["ask.png"],
        "only the submission's own attachment rides the original ask"
    );

    let second = &requests[1];
    let sources = all_image_sources(second);
    assert_eq!(
        sources
            .iter()
            .filter(|source| source.ends_with("ask.png"))
            .count(),
        1,
        "the original attachment appears once: {sources:?}"
    );
    assert_eq!(
        sources
            .iter()
            .filter(|source| source.ends_with("tool.png"))
            .count(),
        1,
        "the tool's picture appears once: {sources:?}"
    );
    let tool_call_id = second
        .messages
        .iter()
        .flat_map(|message| message.tool_calls.iter().map(|call| call.id.clone()))
        .next()
        .expect("the read call is replayed");
    let last = media_message(second);
    assert_eq!(
        last.role,
        Role::User,
        "the tool's picture rides its own user message: {:#?}",
        second.messages
    );
    assert_ne!(
        second
            .messages
            .iter()
            .position(|message| message == last)
            .unwrap(),
        ask_index_second,
        "the image message is not the original ask"
    );
    assert_eq!(
        last.images.len(),
        1,
        "the image message carries exactly the tool-read picture"
    );
    assert!(
        last.images[0].source.ends_with("tool.png"),
        "the projected picture names the path that was read: {}",
        last.images[0].source
    );
    assert!(
        last.text.contains(&tool_call_id),
        "the image message names the operation that read the picture ({tool_call_id}): {}",
        last.text
    );
    assert!(
        last.text.contains("tool.png"),
        "the image message names the path that was read: {}",
        last.text
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn multiple_tool_results_keep_order_and_are_not_duplicated_across_requests() {
    let content = "inspect the pictures";
    let (requests, report) = run(
        "multi-order",
        content,
        vec![attachment("ask.png")],
        vec![
            read_calls(&["tool.png", "other.png"]),
            read_calls(&["notes.txt"]),
            text("done"),
        ],
        CapabilityState::Supported,
        |_| {},
    )
    .await;
    assert_eq!(
        requests.len(),
        3,
        "two tool rounds and the answer: {report:?}"
    );

    let (_, ask_first) = ask_message(&requests[0], content);
    let (_, ask_second) = ask_message(&requests[1], content);
    let (_, ask_third) = ask_message(&requests[2], content);
    assert_eq!(
        ask_first, ask_second,
        "the ask is unchanged after the first tool round"
    );
    assert_eq!(
        ask_first, ask_third,
        "the ask is unchanged after the second tool round"
    );

    let second = &requests[1];
    let operation_ids: Vec<String> = second
        .messages
        .iter()
        .flat_map(|message| message.tool_calls.iter().map(|call| call.id.clone()))
        .collect();
    assert_eq!(
        operation_ids.len(),
        2,
        "two reads in this round: {operation_ids:?}"
    );

    let tail_second = media_message(second);
    assert_eq!(tail_second.role, Role::User, "tool media is a user message");
    assert_eq!(
        tail_second.images.len(),
        2,
        "both tool-read pictures ride the trailing message: {}",
        tail_second.text
    );
    assert!(
        tail_second.images[0].source.ends_with("tool.png"),
        "the first picture keeps its read order: {}",
        tail_second.images[0].source
    );
    assert!(
        tail_second.images[1].source.ends_with("other.png"),
        "the second picture keeps its read order: {}",
        tail_second.images[1].source
    );
    for operation_id in &operation_ids {
        assert!(
            tail_second.text.contains(operation_id),
            "the trailing message names every operation ({operation_id}): {}",
            tail_second.text
        );
    }
    let first_at = tail_second
        .text
        .find(&operation_ids[0])
        .expect("first operation");
    let second_at = tail_second
        .text
        .find(&operation_ids[1])
        .expect("second operation");
    assert!(
        first_at < second_at,
        "the attribution order matches the read order: {}",
        tail_second.text
    );
    let sources = all_image_sources(second);
    assert_eq!(
        sources.len(),
        3,
        "each picture appears exactly once across the request: {sources:?}"
    );
    let names: Vec<&str> = sources
        .iter()
        .map(|source| source.rsplit(['/', '\\']).next().unwrap_or(source))
        .collect();
    assert_eq!(
        names,
        vec!["ask.png", "tool.png", "other.png"],
        "each picture appears once, in provenance order: {sources:?}"
    );

    let third = &requests[2];
    let tail_third = media_message(third);
    assert_eq!(
        tail_second, tail_third,
        "the same projected media message stays in its fixed position, unchanged"
    );
    assert!(
        !third
            .messages
            .iter()
            .any(|message| message.text.contains("not resent in this request")),
        "the visible picture is never described as only previously sent: {:#?}",
        third.messages
    );
    let second_position = second
        .messages
        .iter()
        .position(|message| message == tail_second)
        .expect("the media message position");
    assert_eq!(
        &second.messages[..=second_position],
        &third.messages[..=second_position],
        "the history prefix through the media message is unchanged"
    );
    let third_sources = all_image_sources(third);
    let third_names: Vec<&str> = third_sources
        .iter()
        .map(|source| source.rsplit(['/', '\\']).next().unwrap_or(source))
        .collect();
    assert_eq!(
        third_names,
        vec!["ask.png", "tool.png", "other.png"],
        "every picture stays visible once, with no duplicate tail: {third_sources:?}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn tool_images_stay_visible_in_fixed_positions_while_new_images_append() {
    let content = "read tool, then notes, then other";
    let (requests, report) = run(
        "tool-media-persists",
        content,
        vec![attachment("ask.png")],
        vec![
            read_calls(&["tool.png"]),
            read_calls(&["notes.txt"]),
            read_calls(&["other.png"]),
            text("done"),
        ],
        CapabilityState::Supported,
        |_| {},
    )
    .await;
    assert_eq!(requests.len(), 4, "{report:?}");
    assert_eq!(report.images.len(), 1, "{report:?}");
    assert!(
        report.images[0].sent,
        "the answered request delivered the attachment: {:?}",
        report.images
    );
    assert_eq!(report.images[0].reason, "", "{:?}", report.images);

    let systems: Vec<ChatMessage> = requests
        .iter()
        .map(|request| {
            request
                .messages
                .iter()
                .find(|message| message.role == Role::System)
                .expect("every request carries a system message")
                .clone()
        })
        .collect();
    for (index, system) in systems.iter().enumerate().skip(1) {
        assert_eq!(
            &systems[0], system,
            "the cached system prefix is unchanged on request {index}"
        );
    }

    assert!(
        media_messages(&requests[0]).is_empty(),
        "the first request has read no tool picture yet"
    );
    let first_media = media_message(&requests[1]);
    let first_images = first_media
        .images
        .iter()
        .map(|image| {
            image
                .source
                .rsplit(['/', '\\'])
                .next()
                .unwrap_or(&image.source)
        })
        .collect::<Vec<_>>();
    assert_eq!(
        first_images,
        vec!["tool.png"],
        "the request after the read carries the tool picture as a real image part: {:#?}",
        first_media
    );
    let first_position = requests[1]
        .messages
        .iter()
        .position(|message| message == first_media)
        .expect("media message position");

    let second = &requests[2];
    let second_media = media_message(second);
    assert_eq!(
        first_media, second_media,
        "the answered tool picture stays visible at the same position on the next round"
    );
    assert_eq!(
        &requests[1].messages[..=first_position],
        &second.messages[..=first_position],
        "the history prefix through the projected image is unchanged"
    );
    let second_sources = all_image_sources(second);
    let second_names: Vec<&str> = second_sources
        .iter()
        .map(|source| source.rsplit(['/', '\\']).next().unwrap_or(source))
        .collect();
    assert_eq!(
        second_names,
        vec!["ask.png", "tool.png"],
        "the original attachment and the tool picture appear once each: {second_sources:?}"
    );
    assert!(
        !second
            .messages
            .iter()
            .any(|message| message.text.contains("not resent in this request")),
        "the visible picture is not replaced by a mere notice: {:#?}",
        second.messages
    );

    let third = &requests[3];
    let third_media = media_messages(third);
    assert_eq!(
        third_media.len(),
        2,
        "the new picture appends one more projected message, with no duplicate tail: {:#?}",
        third.messages
    );
    assert_eq!(
        third_media[0], first_media,
        "the earlier tool picture keeps the exact same image part and position"
    );
    let third_sources: Vec<&str> = third_media[1]
        .images
        .iter()
        .map(|image| {
            image
                .source
                .rsplit(['/', '\\'])
                .next()
                .unwrap_or(&image.source)
        })
        .collect();
    assert_eq!(
        third_sources,
        vec!["other.png"],
        "the new picture is carried in the appended image message: {:#?}",
        third_media[1]
    );
    let first_media_position = third
        .messages
        .iter()
        .position(|message| message == first_media)
        .expect("the first media message position");
    let second_media_position = third
        .messages
        .iter()
        .position(|message| message == third_media[1])
        .expect("the second media message position");
    assert!(
        first_media_position < second_media_position,
        "the new image message appends after the fixed earlier one"
    );
    let sources = all_image_sources(third);
    let all_names: Vec<&str> = sources
        .iter()
        .map(|source| source.rsplit(['/', '\\']).next().unwrap_or(source))
        .collect();
    assert_eq!(
        all_names,
        vec!["ask.png", "tool.png", "other.png"],
        "each picture is visible exactly once across the request"
    );

    let (_, ask_first) = ask_message(&requests[0], content);
    let (_, ask_second) = ask_message(&requests[1], content);
    let (_, ask_last) = ask_message(&requests[3], content);
    assert_eq!(
        ask_first, ask_second,
        "the ask is unchanged after the read round"
    );
    assert_eq!(
        ask_first, ask_last,
        "the original ask stays byte-for-byte unchanged"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn failed_provider_outcomes_do_not_mark_attachments_as_sent() {
    let cases = vec![
        (
            "content-filter",
            outcome_with(
                FinishReason::ContentFilter,
                "blocked by filter",
                "",
                Vec::new(),
            ),
        ),
        (
            "finish-error",
            outcome_with(FinishReason::Error, "upstream error", "", Vec::new()),
        ),
        (
            "finish-cancelled",
            outcome_with(FinishReason::Cancelled, "cancelled reply", "", Vec::new()),
        ),
        (
            "reasoning-only",
            outcome_with(FinishReason::Stop, "", "thinking without text", Vec::new()),
        ),
        (
            "tool-use-empty",
            outcome_with(FinishReason::ToolUse, "", "", Vec::new()),
        ),
    ];
    for (label, outcome) in cases {
        let content = "look at ask.png and answer";
        let (requests, report) = run(
            label,
            content,
            vec![attachment("ask.png")],
            vec![outcome],
            CapabilityState::Supported,
            |_| {},
        )
        .await;
        assert_eq!(requests.len(), 1, "{label}: {report:?}");
        assert_eq!(
            all_image_sources(&requests[0]).len(),
            1,
            "{label}: the wired request really carried the attachment"
        );
        assert!(
            !report.images[0].sent,
            "{label}: a failed provider outcome must not mark the image sent: {:?}",
            report.images
        );
        assert!(
            !report.images[0].reason.is_empty(),
            "{label}: the unsent image names why it was not delivered: {:?}",
            report.images
        );
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn empty_stop_retry_does_not_settle_the_first_attempt_as_sent() {
    let content = "look at ask.png and answer";
    let (requests, report) = run(
        "empty-stop-retry",
        content,
        vec![attachment("ask.png")],
        vec![
            outcome_with(FinishReason::Stop, "", "", Vec::new()),
            outcome_with(FinishReason::Stop, "", "thinking without text", Vec::new()),
        ],
        CapabilityState::Supported,
        |_| {},
    )
    .await;
    assert_eq!(
        requests.len(),
        2,
        "the empty completion was retried: {report:?}"
    );
    for (index, request) in requests.iter().enumerate() {
        assert_eq!(
            all_image_sources(request).len(),
            1,
            "request {index} still carries the attachment: {:#?}",
            request.messages
        );
    }
    assert!(
        !report.images[0].sent,
        "neither the empty stop nor its failed retry delivered the attachment: {:?}",
        report.images
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn text_only_turns_gain_no_image_machinery() {
    let content = "read the notes only";
    let (requests, report) = run(
        "text-only",
        content,
        Vec::new(),
        vec![read_calls(&["notes.txt"]), text("done")],
        CapabilityState::Supported,
        |_| {},
    )
    .await;
    assert_eq!(
        requests.len(),
        2,
        "the text read round and the answer: {report:?}"
    );
    for (index, request) in requests.iter().enumerate() {
        assert!(
            all_image_sources(request).is_empty(),
            "request {index} carries no image part: {:#?}",
            request.messages
        );
        assert!(
            request
                .messages
                .iter()
                .all(|message| !message.text.contains("image not sent")),
            "request {index} carries no image placeholder: {:#?}",
            request.messages
        );
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn finalization_does_not_resend_images() {
    let content = "look at the picture and answer";
    let (requests, report) = run(
        "finalization",
        content,
        vec![attachment("ask.png")],
        vec![
            read_calls(&["tool.png"]),
            cut_off("half an ans"),
            text("the full answer"),
        ],
        CapabilityState::Supported,
        |_| {},
    )
    .await;
    assert_eq!(
        requests.len(),
        3,
        "the read round, the cut-off round and the finalization: {report:?}"
    );
    assert!(
        !all_image_sources(&requests[1]).is_empty(),
        "the round after the read carries the tool picture: {:#?}",
        requests[1].messages
    );
    let finalization = &requests[2];
    assert!(
        all_image_sources(finalization).is_empty(),
        "finalization must not resend image payloads: {:#?}",
        finalization.messages
    );
    let finalization_text = finalization
        .messages
        .iter()
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n");
    assert!(
        finalization_text.contains("not resent in this request"),
        "finalization says the already-sent pictures are not resent, not that they never \
         arrived: {finalization_text}"
    );
    assert!(
        !finalization_text.contains("were not transmitted"),
        "a picture sent earlier in the turn must not be described as never transmitted: \
         {finalization_text}"
    );
    assert!(
        finalization_text.contains("ask.png") && finalization_text.contains("tool.png"),
        "the not-resent notice still names both pictures: {finalization_text}"
    );
}

fn large_png() -> Vec<u8> {
    use image::codecs::png::{CompressionType, FilterType, PngEncoder};
    use image::ImageEncoder;
    let mut encoded = Vec::new();
    let mut picture = image::RgbImage::new(2400, 900);
    for (x, y, pixel) in picture.enumerate_pixels_mut() {
        *pixel = image::Rgb([(x % 255) as u8, (y % 255) as u8, 120]);
    }
    PngEncoder::new_with_quality(&mut encoded, CompressionType::Default, FilterType::Sub)
        .write_image(picture.as_raw(), 2400, 900, image::ExtendedColorType::Rgb8)
        .expect("encode the scaled picture");
    encoded
}

#[tokio::test(flavor = "multi_thread")]
async fn finalization_never_sent_media_is_not_described_as_resent() {
    let content = "look at the pictures and answer";
    let (requests, report) = run(
        "finalization-never-sent",
        content,
        vec![attachment("ask.png")],
        vec![
            read_calls(&["tool.png"]),
            cut_off("half an ans"),
            text("the full answer"),
        ],
        CapabilityState::Unsupported,
        |_| {},
    )
    .await;
    assert_eq!(
        requests.len(),
        3,
        "the read round, the cut-off round and the finalization: {report:?}"
    );
    let finalization = &requests[2];
    let text = finalization
        .messages
        .iter()
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n");
    assert!(
        text.contains("[image not sent: the model does not support image input"),
        "media that was never sent is still stated as not sent: {text}"
    );
    assert!(
        !text.contains("not resent in this request"),
        "media that never traveled cannot be called previously sent: {text}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn finalization_of_a_scaled_attachment_does_not_claim_it_was_received_now() {
    let content = "look at the large picture";
    let picture = large_png();
    let digest = pet_kernel::canonical::sha256_digest(&picture);
    let (requests, report) = run(
        "finalization-scaled",
        content,
        vec![TurnAttachment {
            kind: AttachmentKind::Image,
            path: "ask.png".to_string(),
            bytes: picture.len() as u64,
            sha256: Some(digest),
        }],
        vec![cut_off("half an ans"), text("the full answer")],
        CapabilityState::Supported,
        move |workspace| {
            std::fs::write(workspace.join("ask.png"), &picture).expect("large attachment");
        },
    )
    .await;
    assert_eq!(
        requests.len(),
        2,
        "the cut-off round and the finalization: {report:?}"
    );
    let first_text = requests[0]
        .messages
        .iter()
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n");
    assert!(
        first_text.contains("what you received is a smaller re-encode"),
        "the first request really sent the scaled copy and said so: {first_text}"
    );
    let finalization = &requests[1];
    assert!(
        all_image_sources(finalization).is_empty(),
        "finalization does not resend the image payload: {:#?}",
        finalization.messages
    );
    let text = finalization
        .messages
        .iter()
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n");
    assert!(
        text.contains("not resent in this request") && text.contains("sent earlier"),
        "the finalization states the scaled copy was sent earlier, not never sent: {text}"
    );
    assert!(
        !text.contains("what you received is a smaller re-encode"),
        "nothing was received by this request, so it must not claim a fresh re-encode: {text}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn unsupported_image_input_keeps_the_ask_stable_and_states_tool_media_in_tail() {
    let content = "look at the tool picture";
    let (requests, report) = run(
        "unsupported-tail",
        content,
        vec![attachment("ask.png")],
        vec![read_calls(&["tool.png"]), text("done")],
        CapabilityState::Unsupported,
        |_| {},
    )
    .await;
    assert_eq!(
        requests.len(),
        2,
        "the read round and the answer: {report:?}"
    );
    let (_, ask_first) = ask_message(&requests[0], content);
    let (_, ask_second) = ask_message(&requests[1], content);
    assert_eq!(
        ask_first, ask_second,
        "an unsupported model still keeps the original ask unchanged"
    );
    assert!(
        all_image_sources(&requests[1]).is_empty(),
        "an unsupported model receives no image payloads: {:#?}",
        requests[1].messages
    );
    let last = requests[1].messages.last().expect("trailing message");
    assert_eq!(
        last.role,
        Role::User,
        "the tool notice rides a trailing user message"
    );
    assert!(
        last.text
            .contains("[image not sent: the model does not support image input"),
        "the trailing message states the tool picture was not transmitted: {}",
        last.text
    );
    assert!(
        last.text.contains("tool.png"),
        "the trailing message names the file that was read: {}",
        last.text
    );
    assert!(!report.images[0].sent, "{:?}", report.images);
    assert_eq!(
        report.images[0].reason, "the model does not support image input",
        "the record names why the image could not go: {:?}",
        report.images
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn an_outcome_unknown_result_contributes_no_media() {
    let content = "probe the picture";
    let (requests, report, results) = run_with(
        "outcome-unknown",
        content,
        Vec::new(),
        vec![probe_calls(1), text("done")],
        CapabilityState::Supported,
        |_| {},
        |tools| {
            tools.register(Arc::new(MediaProbe {
                outcome: Outcome::OutcomeUnknown,
            }));
        },
    )
    .await;
    assert_eq!(results.len(), 1, "one result record: {results:?}");
    assert_eq!(results[0]["outcome"], "outcome_unknown", "{}", results[0]);
    assert_eq!(results[0]["pairState"], "audit_only", "{}", results[0]);
    assert!(
        results[0].get("media").is_none(),
        "an audit-only result must not record media as shown: {}",
        results[0]
    );
    for (index, request) in requests.iter().enumerate() {
        assert!(
            all_image_sources(request).is_empty(),
            "request {index} must not carry media from an excluded result: {:#?}",
            request.messages
        );
        assert!(
            request
                .messages
                .iter()
                .all(|message| !message.text.contains("tool-read images")),
            "request {index} must not describe excluded media: {:#?}",
            request.messages
        );
    }
    let _ = report;
}

#[tokio::test(flavor = "multi_thread")]
async fn duplicate_media_is_counted_once_per_operation_and_kept_across_operations() {
    let content = "probe the same picture twice";
    let (requests, report, results) = run_with(
        "duplicate-media",
        content,
        Vec::new(),
        vec![probe_calls(2), text("done")],
        CapabilityState::Supported,
        |_| {},
        |tools| {
            tools.register(Arc::new(MediaProbe {
                outcome: Outcome::Succeeded,
            }));
        },
    )
    .await;
    assert_eq!(results.len(), 2, "two result records: {results:?}");
    for result in &results {
        let media = result["media"]
            .as_array()
            .expect("media facts are recorded");
        assert_eq!(
            media.len(),
            1,
            "a duplicated fact inside one operation is recorded once: {result}"
        );
    }
    assert_eq!(
        requests.len(),
        2,
        "one tool round and the answer: {report:?}"
    );
    let second = &requests[1];
    let operation_ids: Vec<String> = second
        .messages
        .iter()
        .flat_map(|message| message.tool_calls.iter().map(|call| call.id.clone()))
        .collect();
    assert_eq!(operation_ids.len(), 2, "{operation_ids:?}");
    let tail = media_message(second);
    assert_eq!(
        tail.role,
        Role::User,
        "tool media rides a projected user message"
    );
    assert_eq!(
        tail.images.len(),
        2,
        "each operation keeps its own attribution for the same file: {}",
        tail.text
    );
    for operation_id in &operation_ids {
        assert_eq!(
            tail.text.matches(operation_id).count(),
            1,
            "each operation is named once in the tail ({operation_id}): {}",
            tail.text
        );
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn an_overflow_refused_request_does_not_mark_attachments_as_sent() {
    let content = "look at ask.png and answer";
    let (probe_requests, probe_report, _) = run_with(
        "overflow-probe",
        content,
        vec![attachment("ask.png")],
        vec![text("probe")],
        CapabilityState::Supported,
        |_| {},
        |_| {},
    )
    .await;
    assert_eq!(probe_requests.len(), 1, "{probe_report:?}");
    let probe_composition = probe_report.request_usage[0]
        .context_composition
        .as_ref()
        .expect("the probe request states its composition");
    let assembly = probe_composition
        .stated_total()
        .saturating_sub(probe_composition.extra_tokens);
    let reserved = probe_composition.reserved_output_tokens;
    // The initial request fits the window with the image; after the 75% overflow shrink the
    // image no longer fits, while the text-only prompt still leaves room for the answer.
    let window = ((assembly + 900 + reserved) * 4).div_ceil(3);

    let error = ProviderError::new(
        ProviderErrorClass::RequestRejected,
        "context_length_exceeded",
    );
    let (requests, report, _) = run_script_with(
        "overflow-refused",
        content,
        vec![attachment("ask.png")],
        ScriptRun {
            limits: ModelLimits::declared(window, 4_096).expect("limits"),
            turns: vec![Err(error), Ok(text("done"))],
            image_input: CapabilityState::Supported,
        },
        |_| {},
        |_| {},
    )
    .await;
    assert_eq!(
        requests.len(),
        2,
        "the refused round and the narrowed retry: {:?}",
        report.reason_codes
    );
    assert_eq!(
        all_image_sources(&requests[0]).len(),
        1,
        "the refused request really carried the attachment: {}",
        requests[0]
            .messages
            .iter()
            .map(|message| message.text.clone())
            .collect::<Vec<_>>()
            .join("\n")
    );
    assert!(
        all_image_sources(&requests[1]).is_empty(),
        "the narrowed window cannot carry the image"
    );
    let retry_text = requests[1]
        .messages
        .iter()
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n");
    assert!(
        retry_text.contains("would not fit the model's declared context window"),
        "the image is refused for the narrowed window: {retry_text}"
    );
    assert!(
        !retry_text.contains("sent earlier in this turn")
            && !retry_text.contains("were sent earlier"),
        "a request the endpoint refused is not a sent attachment: {retry_text}"
    );
    assert!(
        !report.images[0].sent,
        "the final record must not claim the refused attachment was sent: {:?}",
        report.images
    );
    assert!(
        report.images[0]
            .reason
            .contains("would not fit the model's declared context window"),
        "the final record names why the Ready attachment was not sent: {:?}",
        report.images
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn a_mixed_sent_and_new_tool_image_refusal_states_each_picture_separately() {
    let content = "read two pictures in sequence and answer";
    let limits = ModelLimits::declared(131_072, 4_096).expect("limits");
    let probe_turns = vec![
        Ok(read_calls(&["tool.png"])),
        Ok(read_calls(&["other.png"])),
        Ok(text("done")),
    ];
    let (probe_requests, probe_report, _) = run_script_with(
        "mixed-admission-probe",
        content,
        Vec::new(),
        ScriptRun {
            limits,
            turns: probe_turns,
            image_input: CapabilityState::Supported,
        },
        |_| {},
        |_| {},
    )
    .await;
    assert_eq!(probe_requests.len(), 3, "{probe_report:?}");
    let base = |index: usize| {
        let composition = probe_report.request_usage[index]
            .context_composition
            .as_ref()
            .expect("the probe request states its composition");
        composition.estimated_input_tokens - composition.extra_tokens
    };
    let base_second = base(1);
    let base_third = base(2);
    let reserved = 4_096;
    // The composition already charges each projected picture, so `base_third` is the full
    // assembly with both pictures. Leave the third request one token short of admitting the
    // second picture beside the first.
    let window = base_third + reserved - 1;
    assert!(
        base_second + reserved <= window,
        "the first picture must still be admitted: {base_second} vs {window}"
    );

    let (all_requests, report, _) = run_script_with(
        // Same length as the probe label and the fixed-width counter above keeps the two
        // workspace roots the same length, so their token estimates are comparable.
        "mixed-admission-check",
        content,
        Vec::new(),
        ScriptRun {
            limits: ModelLimits::declared(window, reserved).expect("limits"),
            turns: vec![
                Ok(read_calls(&["tool.png"])),
                Ok(read_calls(&["other.png"])),
                // The tight window crosses the proactive compaction threshold before the third
                // round, whose summary request is tool-free; answer it, then the final round.
                Ok(text("summary note")),
                Ok(text("done")),
            ],
            image_input: CapabilityState::Supported,
        },
        |_| {},
        |_| {},
    )
    .await;
    // A compaction summary request carries no tool declarations; the three model rounds do.
    let requests: Vec<_> = all_requests
        .into_iter()
        .filter(|request| !request.tools.is_empty())
        .collect();
    assert_eq!(requests.len(), 3, "{:?}", report.reason_codes);
    let first_images = all_image_sources(&requests[1]);
    let first_sources: Vec<&str> = first_images
        .iter()
        .map(|source| source.rsplit(['/', '\\']).next().unwrap_or(source))
        .collect();
    assert_eq!(
        first_sources,
        vec!["tool.png"],
        "the second request really sends the first picture: {:#?}",
        requests[1].messages
    );
    let second_images = all_image_sources(&requests[2]);
    let second_sources: Vec<&str> = second_images
        .iter()
        .map(|source| source.rsplit(['/', '\\']).next().unwrap_or(source))
        .collect();
    assert_eq!(
        second_sources,
        vec!["tool.png"],
        "the delivered picture stays visible while the window refuses only the new one: {:#?}",
        requests[2].messages
    );
    assert_eq!(
        media_message(&requests[1]),
        media_message(&requests[2]),
        "the delivered picture message keeps its position and bytes"
    );
    let text = requests[2]
        .messages
        .last()
        .expect("the trailing tool-media notice")
        .text
        .clone();
    assert!(
        !text.contains("not resent in this request"),
        "the visible picture is not described as only previously sent: {text}"
    );
    let new_line = notice_line(&text, "other.png");
    assert!(
        new_line.contains("not sent") && !new_line.contains("sent earlier"),
        "the refused picture is stated as not sent: {new_line}"
    );
    assert!(
        new_line.contains("would not fit the model's declared context window"),
        "the new picture names the window as its reason: {new_line}"
    );
    assert!(
        !text.contains("tool.png"),
        "the notice does not mis-describe the visible picture: {text}"
    );
}

#[tokio::test(flavor = "multi_thread")]
async fn one_operation_with_two_media_classifies_each_media_by_its_own_identity() {
    let content = "inspect the mixed media operation";
    let (requests, report, _) = run_with(
        "mixed-media-identity",
        content,
        Vec::new(),
        vec![
            mixed_probe_call(),
            cut_off("half an ans"),
            text("the full answer"),
        ],
        CapabilityState::Supported,
        |_| {},
        |tools| {
            tools.register(Arc::new(MixedMediaProbe));
        },
    )
    .await;
    assert_eq!(requests.len(), 3, "{report:?}");
    assert_eq!(
        all_image_sources(&requests[1]),
        vec![requests[1]
            .messages
            .iter()
            .flat_map(|message| message.images.iter())
            .find(|image| image.source.ends_with("tool.png"))
            .expect("the sendable picture")
            .source
            .clone()],
        "only the sendable picture travels: {:#?}",
        requests[1].messages
    );
    let second_text = requests[1]
        .messages
        .last()
        .expect("the trailing tool-media notice")
        .text
        .clone();
    assert!(
        notice_line(&second_text, "nosend.png").contains("not sent"),
        "the unsendable picture is stated as not sent on the first round: {second_text}"
    );
    assert!(all_image_sources(&requests[2]).is_empty());
    let final_text = requests[2]
        .messages
        .iter()
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join(
            "
",
        );
    let sent_line = notice_line(&final_text, "tool.png");
    assert!(
        sent_line.contains("not resent in this request") && sent_line.contains("sent earlier"),
        "the picture that traveled is not resent: {sent_line}"
    );
    let unsent_line = notice_line(&final_text, "nosend.png");
    assert!(
        unsent_line.contains("not sent") && !unsent_line.contains("sent earlier"),
        "the unsendable picture shares an operation but never traveled: {unsent_line}"
    );
}
