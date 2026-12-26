//! A tool-read picture crosses a turn boundary only when its own projection admission was
//! recorded; a picture a window refused stays refused even if its bytes exist in the store.

use std::path::PathBuf;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use pet_kernel::event::{Category, EffectClass, RiskLevel, TargetKind, VersionState};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, CapabilityState, FinishReason, ModelCapabilities, ModelLimits,
    PermissionMode, PreparedCall, Provider, ProviderError, ProviderErrorClass, ProviderOutcome,
    ProviderRequest, ProviderSink, RecheckOutcome, Role, Tool, ToolCallDraft, ToolContext,
    ToolDescriptor, ToolError, ToolExecution, ToolMediaFact, Usage, TOOL_MEDIA_KEY,
    VISION_BASIS_NATIVE,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity, ToolTarget};
use pet_loop::{
    ApprovalDecision, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering, TurnControl,
    TurnRequest, TurnRunner,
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

const RESERVED: u64 = 4_096;

fn temp_root(label: &str) -> PathBuf {
    static NEXT: AtomicU64 = AtomicU64::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-loop-image-durability-{label}-{}-{:04}",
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
}

impl Scripted {
    fn new(limits: ModelLimits, turns: Vec<ProviderOutcome>) -> Self {
        Self::results(limits, turns.into_iter().map(Ok).collect())
    }

    fn results(limits: ModelLimits, turns: Vec<Result<ProviderOutcome, ProviderError>>) -> Self {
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
        "provider:image-durability"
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

/// A read tool that reports one picture and a long, non-noisy text output so folding its
/// round frees more than the picture's labelled estimate.
struct HugeMediaProbe {
    output: Vec<u8>,
}

impl Tool for HugeMediaProbe {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "media.probe".to_string(),
            implementation_version: "1".to_string(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: 5_000,
            max_output_bytes: 100_000,
            approval_requirement: ApprovalRequirement::None,
            description: "reports a tool-read picture and a long text output".to_string(),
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
        let details = serde_json::json!({ TOOL_MEDIA_KEY: [media_fact("tool.png")] });
        let output = self.output.clone();
        Box::pin(async move {
            let mut execution = ToolExecution::succeeded("read tool.png and long output", output);
            execution.details = Some(details);
            execution
        })
    }
}

fn probe_call() -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(10, 5),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![ToolCallDraft {
            call_index: 0,
            tool_name: "media.probe".to_string(),
            arguments: serde_json::json!({}),
        }],
        attempts: 1,
    }
}

fn long_distinct_text(chars: usize, prefix: &str) -> String {
    let mut text = String::new();
    let mut line = 0usize;
    while text.len() < chars {
        text.push_str(&format!(
            "{prefix} record {line:04}: distinct output marker value {} for the fold window\n",
            line * 37 % 997
        ));
        line += 1;
    }
    text.truncate(chars);
    text
}

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
    store: Store,
}

impl Fixture {
    fn new(label: &str) -> Self {
        let root = temp_root(label);
        let workspace = root.join("workspace");
        std::fs::write(workspace.join("tool.png"), PNG).expect("tool picture");
        let store = Store::open(StoreOptions::new(
            root.join("store"),
            "profile:image-durability",
            "instance:image-durability",
            1,
        ))
        .expect("store opens");
        Fixture {
            root,
            workspace,
            store,
        }
    }

    fn runner(&self, provider: Arc<dyn Provider>) -> TurnRunner {
        let policy =
            PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&self.workspace), 1)
                .journal_root(&pet_kernel::paths::display_path(&self.root.join("journal")));
        TurnRunner::new(
            self.store.clone(),
            provider,
            pet_tools::registry(&self.workspace),
            policy,
            Arc::new(ProcessVerifier::new()),
            LoopConfig {
                provider_id: "provider:image-durability".to_string(),
                model_id: "model:image-durability".to_string(),
                mode: PermissionMode::Interactive,
                interactive: true,
                ui_available: true,
                ..LoopConfig::default()
            },
        )
    }

    fn runner_with_probe(&self, provider: Arc<dyn Provider>, output: Vec<u8>) -> TurnRunner {
        let policy =
            PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&self.workspace), 1)
                .journal_root(&pet_kernel::paths::display_path(&self.root.join("journal")));
        let mut tools = pet_tools::registry(&self.workspace);
        tools.register(Arc::new(HugeMediaProbe { output }));
        TurnRunner::new(
            self.store.clone(),
            provider,
            tools,
            policy,
            Arc::new(ProcessVerifier::new()),
            LoopConfig {
                provider_id: "provider:image-durability".to_string(),
                model_id: "model:image-durability".to_string(),
                mode: PermissionMode::Interactive,
                interactive: true,
                ui_available: true,
                ..LoopConfig::default()
            },
        )
    }

    fn request(&self, turn: u64, content: &str) -> TurnRequest {
        let payload = serde_json::json!({ "text": content });
        let identity = Identity::new(
            "profile:image-durability",
            "instance:image-durability",
            1,
            "backend:local-harness",
            "session:image-durability",
            "branch:image-durability",
        )
        .with_turn(&format!("turn:{turn}"));
        let submission = format!("submission:image-durability-{turn}");
        let dedup = DedupKey::from_identity(&identity, &submission);
        let receipt_id = format!("receipt:image-durability-{turn}");
        let receipt = match self
            .store
            .accept_submission(&dedup, &payload, &receipt_id, None)
            .expect("accept")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("a fresh submission is accepted"),
        };
        TurnRequest {
            identity,
            submission_id: submission,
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

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

async fn drive(runner: &TurnRunner, request: TurnRequest) -> pet_loop::TurnReport {
    let control = TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    };
    runner
        .run_turn(request, control)
        .await
        .expect("the turn runs")
}

fn image_sources(request: &ProviderRequest) -> Vec<String> {
    request
        .messages
        .iter()
        .flat_map(|message| message.images.iter().map(|image| image.source.clone()))
        .collect()
}

fn durable_media_fact(fixture: &Fixture) -> (String, ToolMediaFact) {
    let results: Vec<_> = fixture
        .store
        .read_all_events("session:image-durability", "branch:image-durability")
        .expect("read events")
        .into_iter()
        .filter(|event| event.category == Category::ToolResult)
        .collect();
    let result = results
        .iter()
        .find(|event| {
            event
                .payload
                .get("media")
                .and_then(|media| media.as_array())
                .is_some_and(|media| !media.is_empty())
        })
        .expect("a durable tool result carries media");
    let operation_id = result.payload["operationId"]
        .as_str()
        .expect("the durable result names its operation")
        .to_string();
    let fact: ToolMediaFact =
        serde_json::from_value(result.payload["media"][0].clone()).expect("media fact parses");
    (operation_id, fact)
}

fn durable_media_wire_sha(fixture: &Fixture) -> String {
    durable_media_fact(fixture)
        .1
        .wire_sha256
        .expect("the durable fact names the wire digest")
}

fn media_message_positions(request: &ProviderRequest) -> Vec<usize> {
    request
        .messages
        .iter()
        .enumerate()
        .filter(|(_, message)| {
            message.role == Role::User
                && message
                    .text
                    .starts_with(pet_context::TOOL_MEDIA_MESSAGE_HEADER)
        })
        .map(|(index, _)| index)
        .collect()
}

async fn probe_base(label: &str) -> (u64, Vec<ProviderRequest>) {
    let fixture = Fixture::new(label);
    let limits = ModelLimits::declared(131_072, RESERVED).expect("limits");
    let provider = Arc::new(Scripted::new(
        limits,
        vec![read_call("tool.png"), text("first")],
    ));
    let runner = fixture.runner(provider.clone());
    let report = drive(&runner, fixture.request(1, "read tool.png and describe it")).await;
    let requests = provider.requests();
    assert_eq!(requests.len(), 2, "{report:?}");
    let composition = report.request_usage[1]
        .context_composition
        .as_ref()
        .expect("the second request states its composition");
    let base = composition
        .estimated_input_tokens
        .saturating_sub(composition.extra_tokens);
    fixture.cleanup();
    (base, requests)
}

#[tokio::test(flavor = "multi_thread")]
async fn an_admitted_tool_image_is_recovered_on_the_next_turn() {
    let fixture = Fixture::new("recover-crossturn");
    let limits = ModelLimits::declared(131_072, RESERVED).expect("limits");
    let provider = Arc::new(Scripted::new(
        limits,
        vec![
            read_call("tool.png"),
            text("first answer"),
            text("second answer"),
        ],
    ));
    let runner = fixture.runner(provider.clone());
    let first = drive(&runner, fixture.request(1, "read tool.png and describe it")).await;
    assert_eq!(provider.requests().len(), 2, "{first:?}");
    let first_requests = provider.requests();
    assert_eq!(
        image_sources(&first_requests[1]).len(),
        1,
        "turn one's second request really carried the picture"
    );

    let second = drive(&runner, fixture.request(2, "what was in that picture?")).await;
    let requests = provider.requests();
    assert_eq!(
        requests.len(),
        3,
        "turn two makes one request: {:?}",
        second.terminal_state
    );
    let second_request = &requests[2];
    let sources = image_sources(second_request);
    assert_eq!(
        sources.len(),
        1,
        "the admitted picture is recovered from its durable admission: {:#?}",
        second_request.messages
    );
    assert!(
        sources[0].ends_with("tool.png"),
        "the recovered picture is the one admitted in turn one: {sources:?}"
    );
    let media_positions = media_message_positions(second_request);
    assert_eq!(
        media_positions.len(),
        1,
        "the recovered picture stays in its fixed projected position"
    );
    let ask_position = second_request
        .messages
        .iter()
        .position(|message| message.text.contains("what was in that picture?"))
        .expect("the second turn's ask is present");
    assert!(
        media_positions[0] < ask_position,
        "the historical picture stays before the new ask: {:#?}",
        second_request.messages
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_window_refused_tool_image_never_returns_on_the_next_turn_even_if_its_bytes_exist() {
    let (base, _) = probe_base("refuse-probe").await;
    let fixture = Fixture::new("refuse-check");
    let refusing_window = base.saturating_add(RESERVED).saturating_sub(1);
    let limits = ModelLimits::declared(refusing_window, RESERVED).expect("limits");
    let provider = Arc::new(Scripted::new(
        limits,
        vec![read_call("tool.png"), text("first answer")],
    ));
    let runner = fixture.runner(provider.clone());
    let first = drive(&runner, fixture.request(1, "read tool.png and describe it")).await;
    let first_requests = provider.requests();
    assert_eq!(first_requests.len(), 2, "{first:?}");
    assert!(
        image_sources(&first_requests[1]).is_empty(),
        "one token short refuses the picture: {:#?}",
        first_requests[1].messages
    );
    let refusal_text = first_requests[1]
        .messages
        .iter()
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n");
    assert!(
        refusal_text.contains("would not fit the model's declared context window"),
        "the refusal names the window: {refusal_text}"
    );

    let results: Vec<_> = fixture
        .store
        .read_all_events("session:image-durability", "branch:image-durability")
        .expect("read events")
        .into_iter()
        .filter(|event| event.category == Category::ToolResult)
        .collect();
    assert_eq!(results.len(), 1, "the tool result is durable");
    let fact = results[0].payload["media"][0].clone();
    assert_eq!(results[0].payload["outcome"], "succeeded");
    let wire_sha = fact["wireSha256"]
        .as_str()
        .expect("the durable fact names the wire digest")
        .to_string();
    assert!(
        fixture.store.get_blob(&wire_sha).is_err(),
        "a refused picture leaves no durable media blob"
    );
    // Simulate bytes that exist anyway (another producer or an old build): presence of the
    // media bytes alone is not admission evidence.
    fixture.store.put_blob(PNG).expect("put raw media bytes");

    let generous = ModelLimits::declared(131_072, RESERVED).expect("limits");
    let second_provider = Arc::new(Scripted::new(generous, vec![text("second answer")]));
    let second_runner = fixture.runner(second_provider.clone());
    let second = drive(
        &second_runner,
        fixture.request(2, "what did the earlier tool read return?"),
    )
    .await;
    let requests = second_provider.requests();
    assert_eq!(
        requests.len(),
        1,
        "the second turn makes one request: {:?}",
        second.terminal_state
    );
    assert!(
        image_sources(&requests[0]).is_empty(),
        "a previously refused picture must not re-enter history on the next turn: {:#?}",
        requests[0].messages
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_provider_refusal_after_reading_the_picture_does_not_make_it_recoverable() {
    let fixture = Fixture::new("provider-refusal");
    let limits = ModelLimits::declared(131_072, RESERVED).expect("limits");
    let provider = Arc::new(Scripted::new(
        limits,
        vec![
            read_call("tool.png"),
            outcome_with(
                FinishReason::ContentFilter,
                "blocked by filter",
                "",
                Vec::new(),
            ),
        ],
    ));
    let runner = fixture.runner(provider.clone());
    let first = drive(&runner, fixture.request(1, "read tool.png and describe it")).await;
    let requests = provider.requests();
    assert_eq!(
        requests.len(),
        2,
        "the read round and the refused round: {:?}",
        first.terminal_state
    );
    assert_eq!(
        image_sources(&requests[1]).len(),
        1,
        "the refused request really carried the picture: {:#?}",
        requests[1].messages
    );
    let wire_sha = durable_media_wire_sha(&fixture);
    assert!(
        fixture.store.get_blob(&wire_sha).is_ok(),
        "assembly persisted the content bytes for the current request"
    );

    let generous = ModelLimits::declared(131_072, RESERVED).expect("limits");
    let second_provider = Arc::new(Scripted::new(generous, vec![text("second answer")]));
    let second_runner = fixture.runner(second_provider.clone());
    let second = drive(
        &second_runner,
        fixture.request(2, "what did the earlier tool read return?"),
    )
    .await;
    let second_requests = second_provider.requests();
    assert_eq!(
        second_requests.len(),
        1,
        "the second turn makes one request: {:?}",
        second.terminal_state
    );
    assert!(
        image_sources(&second_requests[0]).is_empty(),
        "a provider-refused picture has no delivery proof and must not recover next turn: {:#?}",
        second_requests[0].messages
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_request_that_terminates_before_an_answer_does_not_make_the_picture_recoverable() {
    let fixture = Fixture::new("crash-before-answer");
    let limits = ModelLimits::declared(131_072, RESERVED).expect("limits");
    let provider = Arc::new(Scripted::results(
        limits,
        vec![
            Ok(read_call("tool.png")),
            Err(ProviderError::new(
                ProviderErrorClass::Transport,
                "connection closed before the provider answered",
            )),
        ],
    ));
    let runner = fixture.runner(provider.clone());
    let first = drive(&runner, fixture.request(1, "read tool.png and describe it")).await;
    let requests = provider.requests();
    assert_eq!(
        requests.len(),
        2,
        "the read round and the request that terminated: {:?}",
        first.terminal_state
    );
    assert_eq!(
        image_sources(&requests[1]).len(),
        1,
        "the terminated request really carried the picture: {:#?}",
        requests[1].messages
    );
    let wire_sha = durable_media_wire_sha(&fixture);
    assert!(
        fixture.store.get_blob(&wire_sha).is_ok(),
        "the content bytes from assembly are still present"
    );

    let generous = ModelLimits::declared(131_072, RESERVED).expect("limits");
    let second_provider = Arc::new(Scripted::new(generous, vec![text("second answer")]));
    let second_runner = fixture.runner(second_provider.clone());
    let second = drive(
        &second_runner,
        fixture.request(2, "what did the earlier tool read return?"),
    )
    .await;
    let second_requests = second_provider.requests();
    assert_eq!(
        second_requests.len(),
        1,
        "the second turn makes one request: {:?}",
        second.terminal_state
    );
    assert!(
        image_sources(&second_requests[0]).is_empty(),
        "a request terminated before an answer leaves no delivery proof: {:#?}",
        second_requests[0].messages
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn a_refused_then_folded_out_picture_is_not_proven_by_a_successful_answer() {
    let ask = long_distinct_text(5_000, "ask");
    let output = long_distinct_text(5_900, "probe output");
    let notes = long_distinct_text(3_000, "notes");

    // Probe with a generous window: request 2 carries the picture and request 3 carries the
    // round-two notes result beside the still-visible picture. Derive the exact window where
    // request 2 refuses the picture but request 3 is over budget and folds round one out.
    let probe = Fixture::new("wire-fold-probe");
    std::fs::write(probe.workspace.join("notes.txt"), &notes).expect("notes");
    let generous = ModelLimits::declared(131_072, RESERVED).expect("limits");
    let probe_provider = Arc::new(Scripted::new(
        generous,
        vec![probe_call(), read_call("notes.txt"), text("probe final")],
    ));
    let probe_runner = probe.runner_with_probe(probe_provider.clone(), output.clone().into_bytes());
    let probe_report = drive(&probe_runner, probe.request(1, &ask)).await;
    let probe_requests = probe_provider.requests();
    assert_eq!(probe_requests.len(), 3, "{probe_report:?}");
    let probe_media_message = probe_requests[1]
        .messages
        .iter()
        .find(|message| {
            message.role == Role::User
                && message
                    .text
                    .starts_with(pet_context::TOOL_MEDIA_MESSAGE_HEADER)
        })
        .expect("the generous probe carries the projected picture");
    let image_cost = pet_context::message_tokens(std::slice::from_ref(probe_media_message));
    let composition_estimate = |index: usize| {
        let composition = probe_report.request_usage[index]
            .context_composition
            .as_ref()
            .expect("the probe request states its composition");
        composition
            .estimated_input_tokens
            .saturating_sub(composition.extra_tokens)
    };
    let second_with_image = composition_estimate(1);
    let third_with_image = composition_estimate(2);
    let third_without_image = third_with_image.saturating_sub(image_cost);
    let window = third_without_image
        .saturating_add(RESERVED)
        .saturating_sub(1);
    assert!(
        second_with_image > third_without_image.saturating_sub(1),
        "the chosen window must refuse the picture on request two: {second_with_image} vs room {}",
        third_without_image.saturating_sub(1)
    );
    probe.cleanup();

    let fixture = Fixture::new("wire-fold-check");
    std::fs::write(fixture.workspace.join("notes.txt"), &notes).expect("notes");
    let limits = ModelLimits::declared(window, RESERVED).expect("limits");
    let provider = Arc::new(Scripted::new(
        limits,
        vec![
            probe_call(),
            read_call("notes.txt"),
            // A new cut asks the model for a semantic summary before the round that carries it.
            text("summary draft"),
            text("final answer"),
        ],
    ));
    let runner = fixture.runner_with_probe(provider.clone(), output.into_bytes());
    let first = drive(&runner, fixture.request(1, &ask)).await;
    let requests = provider.requests();
    assert_eq!(
        requests.len(),
        4,
        "the refused round, the notes round, the summary ask and the folded final round: {:?}",
        first.terminal_state
    );
    assert!(
        image_sources(&requests[1]).is_empty(),
        "the picture is window-refused on request two: {:#?}",
        requests[1].messages
    );
    let refusal_text = requests[1]
        .messages
        .iter()
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n");
    assert!(
        refusal_text.contains("would not fit the model's declared context window"),
        "request two states the window refusal: {refusal_text}"
    );
    let folded_round = requests.last().expect("the folded final round");
    assert!(
        image_sources(folded_round).is_empty(),
        "the folded final round no longer carries the picture on the wire: {:#?}",
        folded_round.messages
    );
    assert!(
        folded_round
            .messages
            .iter()
            .any(|message| message.text.contains(pet_context::SUMMARY_MARKER)),
        "the final round really folded the picture's round into a summary: {:#?}",
        folded_round.messages
    );

    let (operation_id, fact) = durable_media_fact(&fixture);
    let wire_sha = fact.wire_sha256.clone().expect("wire digest");
    assert!(
        fixture.store.get_blob(&wire_sha).is_ok(),
        "admission persisted the content bytes for the folded request"
    );
    // The proof is content-addressed over the durable fact; a successful answer for a request
    // that did not carry the picture must leave no such proof blob behind.
    let proof = format!(
        "{{\"version\":\"pet-loop/media-admission/v1\",\"operationId\":\"{}\",\"source\":\"{}\",\"mime\":\"{}\",\"sha256\":\"{}\",\"bytes\":{}}}",
        operation_id,
        fact.source,
        fact.mime,
        wire_sha,
        fact.wire_bytes.unwrap_or(fact.bytes)
    );
    let proof_digest = pet_kernel::canonical::sha256_digest(proof.as_bytes());
    assert!(
        fixture.store.get_blob(&proof_digest).is_err(),
        "a picture folded out of the delivered wire gets no admission proof"
    );

    let second_provider = Arc::new(Scripted::new(generous, vec![text("second answer")]));
    let second_runner = fixture.runner(second_provider.clone());
    let second = drive(
        &second_runner,
        fixture.request(2, "what did the earlier tool read return?"),
    )
    .await;
    let second_requests = second_provider.requests();
    assert_eq!(
        second_requests.len(),
        1,
        "the second turn makes one request: {:?}",
        second.terminal_state
    );
    assert!(
        image_sources(&second_requests[0]).is_empty(),
        "the folded-out picture cannot be recovered on the next turn: {:#?}",
        second_requests[0].messages
    );
    fixture.cleanup();
}
