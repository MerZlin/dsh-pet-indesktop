//! Child results are injected on every assembly path, not only the first one.
//!
//! Three assemblies build a request: the initial one, the reassembly after the tool
//! catalog degrades (D6), and the recomposition around an adopted semantic summary.
//! Each must charge the child blocks, place them in the dynamic tail, and keep the
//! pending refs tied to blocks that are really in the request.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};

use pet_kernel::event::{Category, TerminalState};
use pet_kernel::ports::{
    AsyncInputSource, AsyncWaitReadiness, AsyncWaitSelector, BoxFut, CapabilityState,
    ChildAdoption, ChildPending, ChildResultSource, ChildTurnScope, FinishReason,
    ModelCapabilities, ModelLimits, PermissionMode, Provider, ProviderError, ProviderOutcome,
    ProviderRequest, ProviderSink, Role, ToolCallDraft, Usage,
};
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::{
    ApprovalDecision, AttachmentKind, LoopConfig, ProcessVerifier, ScriptedBroker, SharedSteering,
    TurnAttachment, TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{Store, StoreOptions};

const RECEIPT: &str = "task:child@1";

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
        "provider:child-injection"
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
        self.requests
            .lock()
            .expect("requests")
            .push(request.clone());
        Box::pin(async move {
            let outcome = if request
                .messages
                .iter()
                .any(|message| message.text.contains("You are compacting earlier turns"))
            {
                ProviderOutcome {
                    finish_reason: FinishReason::Stop,
                    usage: Usage::reported(10, 5),
                    text: r#"{"unfinished":["SEMANTIC-SUMMARY-MARKER"]}"#.to_string(),
                    reasoning: String::new(),
                    tool_calls: Vec::new(),
                    attempts: 1,
                }
            } else {
                self.turns
                    .lock()
                    .expect("script")
                    .pop_front()
                    .expect("the script answers every request")
            };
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

fn write_call(path: &str, content: &str) -> ProviderOutcome {
    ProviderOutcome {
        finish_reason: FinishReason::ToolUse,
        usage: Usage::reported(10, 5),
        text: String::new(),
        reasoning: String::new(),
        tool_calls: vec![ToolCallDraft {
            call_index: 0,
            tool_name: "fs.write".to_string(),
            arguments: serde_json::json!({ "path": path, "content": content }),
        }],
        attempts: 1,
    }
}

struct ReadySource {
    text: String,
    coordinates: Option<String>,
    accepted: Mutex<Vec<String>>,
}

impl ReadySource {
    fn new(text: &str, coordinates: Option<&str>) -> Arc<Self> {
        Arc::new(ReadySource {
            text: text.to_string(),
            coordinates: coordinates.map(str::to_string),
            accepted: Mutex::new(Vec::new()),
        })
    }

    fn accepted_refs(&self) -> Vec<String> {
        self.accepted.lock().expect("accepted").clone()
    }
}

impl ChildResultSource for ReadySource {
    fn adopted_for_turn(&self, _scope: &ChildTurnScope) -> Option<ChildAdoption> {
        Some(ChildAdoption {
            text: self.text.clone(),
            refs: vec![RECEIPT.to_string()],
        })
    }

    fn progress_coordinates(&self, _scope: &ChildTurnScope) -> Option<String> {
        self.coordinates.clone()
    }

    fn accepted(&self, _scope: &ChildTurnScope, refs: &[String]) {
        self.accepted
            .lock()
            .expect("accepted")
            .extend(refs.iter().cloned());
    }
}

/// A child result that becomes available only after the first request was answered.
///
/// The first build asks and gets nothing; every later build is offered the block. That is
/// the shape of a child finishing while the parent is mid-turn.
struct LateSource {
    asks: AtomicU64,
    text: String,
    accepted: Mutex<Vec<String>>,
}

impl LateSource {
    fn new(text: &str) -> Arc<Self> {
        Arc::new(LateSource {
            asks: AtomicU64::new(0),
            text: text.to_string(),
            accepted: Mutex::new(Vec::new()),
        })
    }

    fn accepted_refs(&self) -> Vec<String> {
        self.accepted.lock().expect("accepted").clone()
    }
}

impl ChildResultSource for LateSource {
    fn adopted_for_turn(&self, _scope: &ChildTurnScope) -> Option<ChildAdoption> {
        let ask = self.asks.fetch_add(1, Ordering::SeqCst);
        if ask == 0 {
            return None;
        }
        Some(ChildAdoption {
            text: self.text.clone(),
            refs: vec![RECEIPT.to_string()],
        })
    }

    fn accepted(&self, _scope: &ChildTurnScope, refs: &[String]) {
        self.accepted
            .lock()
            .expect("accepted")
            .extend(refs.iter().cloned());
    }
}

struct Fixture {
    root: PathBuf,
    workspace: PathBuf,
}

impl Fixture {
    fn new(label: &str) -> Self {
        let root = std::env::temp_dir().join(format!(
            "pet-loop-child-injection-{label}-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .expect("clock")
                .as_nanos()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let workspace = root.join("workspace");
        std::fs::create_dir_all(&workspace).expect("workspace");
        Fixture { root, workspace }
    }

    fn cleanup(&self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }

    fn runner(
        &self,
        store: Store,
        provider: Arc<Scripted>,
        source: Option<Arc<dyn ChildResultSource>>,
    ) -> TurnRunner {
        self.runner_with_child_close_idle(store, provider, source, None)
    }

    fn runner_with_child_close_idle(
        &self,
        store: Store,
        provider: Arc<Scripted>,
        source: Option<Arc<dyn ChildResultSource>>,
        child_close_idle_ms: Option<u64>,
    ) -> TurnRunner {
        self.runner_with_options(store, provider, source, child_close_idle_ms, None, None)
    }

    fn runner_with_options(
        &self,
        store: Store,
        provider: Arc<Scripted>,
        source: Option<Arc<dyn ChildResultSource>>,
        child_close_idle_ms: Option<u64>,
        max_model_requests: Option<u64>,
        max_wall_clock_ms: Option<u64>,
    ) -> TurnRunner {
        let policy =
            PolicyConfig::for_workspace(&pet_kernel::paths::display_path(&self.workspace), 1)
                .journal_root(&pet_kernel::paths::display_path(&self.root.join("journal")));
        let mut config = LoopConfig {
            provider_id: "provider:child-injection".to_string(),
            model_id: "model:child-injection".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        };
        if let Some(ms) = child_close_idle_ms {
            config.child_close_idle_ms = ms;
        }
        if let Some(limit) = max_model_requests {
            config.budget.max_model_requests = Some(limit);
        }
        if let Some(limit) = max_wall_clock_ms {
            config.budget.max_wall_clock_ms = limit;
            // A number alone is not a statement: the close wait only treats it as a ceiling
            // when the caller explicitly asked for one.
            config.wall_clock_explicit = true;
        }
        let mut runner = TurnRunner::new(
            store,
            provider,
            pet_tools::registry(&self.workspace),
            policy,
            Arc::new(ProcessVerifier::new()),
            config,
        );
        if let Some(source) = source {
            runner = runner.with_child_results(source);
        }
        runner
    }
}

fn open_store(root: &Path, label: &str) -> Store {
    let store_dir = root.join(format!("store-{label}"));
    let _ = std::fs::remove_dir_all(&store_dir);
    Store::open(StoreOptions::new(
        store_dir,
        "profile:child-injection",
        "instance:child-injection",
        1,
    ))
    .expect("store opens")
}

fn request_for(store: &Store, turn_id: &str, submission: &str, content: &str) -> TurnRequest {
    let payload = serde_json::json!({ "text": content });
    let identity = Identity::new(
        "profile:child-injection",
        "instance:child-injection",
        1,
        "backend:local-harness",
        "session:child-injection",
        "branch:child-injection",
    )
    .with_turn(turn_id);
    let dedup = DedupKey::from_identity(&identity, submission);
    let receipt = match store
        .accept_submission(
            &dedup,
            &payload,
            &format!("receipt:{}", submission.replace(':', "-")),
            None,
        )
        .expect("accept")
    {
        AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
        AcceptOutcome::Conflict { .. } => panic!("a fresh store admits the submission"),
    };
    TurnRequest {
        identity,
        submission_id: submission.to_string(),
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

fn control() -> TurnControl {
    TurnControl {
        cancel: CancelToken::new(),
        display: Arc::new(pet_loop::NullDisplay),
        approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
        steering: Arc::new(SharedSteering::new()),
    }
}

fn joined_texts(request: &ProviderRequest) -> String {
    request
        .messages
        .iter()
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n")
}

fn system_text(request: &ProviderRequest) -> String {
    request
        .messages
        .iter()
        .filter(|message| message.role == Role::System)
        .map(|message| message.text.clone())
        .collect::<Vec<_>>()
        .join("\n")
}

async fn run_target(
    fixture: &Fixture,
    store: Store,
    limits: ModelLimits,
    turns: Vec<ProviderOutcome>,
    source: Arc<dyn ChildResultSource>,
) -> (Vec<ProviderRequest>, pet_loop::TurnReport) {
    let provider = Arc::new(Scripted::new(limits, turns));
    let runner = fixture.runner(store.clone(), provider.clone(), Some(source));
    let request = request_for(&store, "turn:target", "submission:target", "do the work");
    let report = runner
        .run_turn(request, control())
        .await
        .expect("the turn runs");
    (provider.requests(), report)
}

#[tokio::test(flavor = "multi_thread")]
async fn initial_assembly_injects_child_result_and_coordinates_with_their_charge() {
    let fixture = Fixture::new("initial");
    let source = ReadySource::new("CHILD-RESULT-INITIAL", Some("CHILD-COORDINATES-INITIAL"));
    let store = open_store(&fixture.root, "initial");
    let (requests, report) = run_target(
        &fixture,
        store,
        ModelLimits::declared(131_072, 4_096).expect("limits"),
        vec![text("done")],
        Arc::clone(&source) as Arc<dyn ChildResultSource>,
    )
    .await;
    assert_eq!(requests.len(), 1, "{report:?}");
    let composition = report.request_usage[0]
        .context_composition
        .as_ref()
        .expect("the request states its composition");
    assert_eq!(
        composition.stated_total(),
        composition.estimated_input_tokens,
        "the parts add up to the total"
    );
    let child_body = pet_context::estimate_tokens("CHILD-RESULT-INITIAL")
        + pet_context::estimate_tokens("CHILD-COORDINATES-INITIAL");
    let environment = requests[0]
        .messages
        .iter()
        .find(|message| message.text.starts_with("[environment]"))
        .expect("environment");
    let live_goal = requests[0]
        .messages
        .iter()
        .find(|message| message.text.contains("[live context] goal.objective"))
        .expect("the original goal is part of the request");
    assert_eq!(
        composition.dynamic_tail_tokens,
        pet_context::estimate_tokens("do the work")
            + child_body
            + pet_context::estimate_tokens(&environment.text)
            + pet_context::estimate_tokens(&live_goal.text),
        "the injected child blocks and original goal are in the dynamic tail, without their envelopes"
    );
    let assembled_and_child_messages = requests[0].messages.len();
    assert_eq!(
        composition.protocol_overhead_tokens,
        pet_context::MESSAGE_ENVELOPE_TOKENS * assembled_and_child_messages as u64,
        "the injected child blocks' envelopes are counted in protocol overhead"
    );
    let joined = joined_texts(&requests[0]);
    assert!(
        joined.contains("CHILD-RESULT-INITIAL"),
        "the completed child result is in the first request: {joined}"
    );
    assert!(
        joined.contains("CHILD-COORDINATES-INITIAL"),
        "the in-flight coordinates are in the first request: {joined}"
    );
    assert_eq!(
        source.accepted_refs(),
        vec![RECEIPT.to_string()],
        "the answered request counts the child result as read"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn catalog_degradation_reassembly_keeps_the_child_result_and_its_charge() {
    let fixture = Fixture::new("degradation");
    let block = format!(
        "CHILD-RESULT-DEGRADED {}",
        "the child's summary is large enough to push the full catalogue out of the window "
            .repeat(70)
    );

    let probe_source = ReadySource::new(&block, Some("CHILD-COORDINATES-DEGRADED"));
    let store = open_store(&fixture.root, "degradation-probe");
    let tool_tokens = pet_context::estimate_tokens(
        &serde_json::to_string(&pet_tools::registry(&fixture.workspace).declarations())
            .expect("declarations serialise"),
    );
    let probe_limits = ModelLimits::declared(131_072, 4_096).expect("limits");
    let (_, probe_report) = run_target(
        &fixture,
        store,
        probe_limits,
        vec![text("probe")],
        Arc::clone(&probe_source) as Arc<dyn ChildResultSource>,
    )
    .await;
    let probe_row = &probe_report.request_usage[0];
    let probe_composition = probe_row
        .context_composition
        .as_ref()
        .expect("the probe request states its composition");
    let base = probe_composition
        .estimated_input_tokens
        .saturating_sub(probe_composition.extra_tokens);
    let extra = probe_composition.extra_tokens;
    assert!(
        base > tool_tokens,
        "the probe assembly includes the tool declarations and the child block: {base} vs \
         {tool_tokens}"
    );

    // No room for the reserved answer with the full declarations and the child block in the
    // prompt: D6 has to degrade on this very assembly, then rebuild the prompt.
    let window = base.saturating_add(extra);
    let source = ReadySource::new(&block, Some("CHILD-COORDINATES-DEGRADED"));
    let store = open_store(&fixture.root, "degradation");
    let (requests, report) = run_target(
        &fixture,
        store,
        ModelLimits::declared(window, 4_096).expect("limits"),
        vec![text("done")],
        Arc::clone(&source) as Arc<dyn ChildResultSource>,
    )
    .await;
    assert_eq!(
        requests.len(),
        1,
        "the degraded request went out: {:?} {:?}",
        report.terminal_state,
        report.reason_codes
    );
    assert!(
        system_text(&requests[0]).contains("toolCatalogDegraded: true"),
        "the window forced the catalog degradation this test is about: base={base} extra={extra} window={window} probe={probe_composition:?} target_usage={:?} system={}",
        report.request_usage,
        system_text(&requests[0])
    );
    let joined = joined_texts(&requests[0]);
    assert!(
        joined.contains("CHILD-RESULT-DEGRADED"),
        "the degraded reassembly still carries the completed child result: {joined}"
    );
    assert!(joined.contains("CHILD-COORDINATES-DEGRADED"));
    assert!(
        joined.contains("[live context] goal.objective"),
        "degrading the tool catalog must make room for the original goal: {joined}"
    );
    assert_eq!(
        source.accepted_refs(),
        vec![RECEIPT.to_string()],
        "the refs were only pending while the result was really in the request"
    );
    fixture.cleanup();
}

#[tokio::test(flavor = "multi_thread")]
async fn semantic_summary_recomposition_keeps_the_child_result_and_its_charge() {
    let fixture = Fixture::new("semantic");
    std::fs::write(fixture.workspace.join("notes.txt"), "the tiny note\n").expect("note");
    // The oldest turn is large so folding it actually frees the room the later result needs.
    let old_large = format!("OLD-TURN-CONTENT {}", "x".repeat(6_000));

    let child_block = format!(
        "CHILD-RESULT-SUMMARY {}",
        "the child's result arrived mid-turn and must survive the recomposition ".repeat(40)
    );

    async fn seed_turns(fixture: &Fixture, store: Store, old_large: &str) {
        let provider = Arc::new(Scripted::new(
            ModelLimits::declared(131_072, 4_096).expect("limits"),
            vec![
                text("ok 1"),
                text("ok 2"),
                text("ok 3"),
                text("ok 4"),
                text("ok 5"),
            ],
        ));
        for (index, content) in [
            old_large,
            "small turn 2",
            "small turn 3",
            "small turn 4",
            "small turn 5",
        ]
        .into_iter()
        .enumerate()
        {
            let turn_id = format!("turn:seed-{}", index + 1);
            let runner = fixture.runner(store.clone(), provider.clone(), None);
            let request = request_for(
                &store,
                &turn_id,
                &format!("submission:seed-{}", index + 1),
                content,
            );
            runner
                .run_turn(request, control())
                .await
                .expect("the seeded turn runs");
        }
    }

    let probe_store = open_store(&fixture.root, "semantic-probe");
    seed_turns(&fixture, probe_store.clone(), &old_large).await;
    let probe_source = LateSource::new(&child_block);
    let probe_limits = ModelLimits::declared(131_072, 4_096).expect("limits");
    let (probe_requests, probe_report) = run_target(
        &fixture,
        probe_store,
        probe_limits,
        vec![read_call("notes.txt"), text("done")],
        Arc::clone(&probe_source) as Arc<dyn ChildResultSource>,
    )
    .await;
    assert_eq!(
        probe_requests.len(),
        2,
        "the probe reads and answers: {:?}",
        probe_report.terminal_state
    );
    let first_total = probe_report.request_usage[0]
        .context_composition
        .as_ref()
        .expect("probe composition")
        .estimated_input_tokens;
    let second_total = probe_report.request_usage[1]
        .context_composition
        .as_ref()
        .expect("probe composition")
        .estimated_input_tokens;
    assert!(
        second_total > first_total + 400,
        "the second probe request is large enough to force a cut below: {first_total} vs \
         {second_total}"
    );

    // First request fits with its reserved answer; the second — with the tool result and the
    // newly offered child block — does not, so the assembler cuts and asks for a semantic
    // summary. The adopted summary changes the text, so the state is recomposed around it.
    let window = first_total + 400 + 100;
    let store = open_store(&fixture.root, "semantic");
    seed_turns(&fixture, store.clone(), &old_large).await;
    let source = LateSource::new(&child_block);
    let (requests, report) = run_target(
        &fixture,
        store,
        ModelLimits::declared(window, 4_096).expect("limits"),
        vec![read_call("notes.txt"), text("done")],
        Arc::clone(&source) as Arc<dyn ChildResultSource>,
    )
    .await;
    let rounds: Vec<&ProviderRequest> = requests
        .iter()
        .filter(|request| {
            !request
                .messages
                .iter()
                .any(|message| message.text.contains("You are compacting earlier turns"))
        })
        .collect();
    assert_eq!(
        rounds.len(),
        2,
        "a read round and its answer went out: {:?} {:?}",
        report.terminal_state,
        report.reason_codes
    );
    assert!(
        requests.iter().any(|request| request
            .messages
            .iter()
            .any(|message| message.text.contains("You are compacting earlier turns"))),
        "the cut asked the model for a semantic summary"
    );
    let final_round = joined_texts(rounds[1]);
    assert!(
        final_round.contains("SEMANTIC-SUMMARY-MARKER"),
        "the adopted semantic summary reaches the recomposed request: {final_round}"
    );
    assert!(
        final_round.contains("CHILD-RESULT-SUMMARY"),
        "the recomposition around the adopted summary still carries the child result: \
         {final_round}"
    );
    assert_eq!(
        source.accepted_refs(),
        vec![RECEIPT.to_string()],
        "the pending refs match a result that is really in the answered request"
    );
    fixture.cleanup();
}

const PNG: &[u8] = &[
    0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A, 0x00, 0x00, 0x00, 0x0D, 0x49, 0x48, 0x44, 0x52,
    0x00, 0x00, 0x00, 0x01, 0x00, 0x00, 0x00, 0x01, 0x08, 0x06, 0x00, 0x00, 0x00, 0x1F, 0x15, 0xC4,
    0x89, 0x00, 0x00, 0x00, 0x0A, 0x49, 0x44, 0x41, 0x54, 0x78, 0x9C, 0x63, 0x00, 0x01, 0x00, 0x00,
    0x05, 0x00, 0x01, 0x0D, 0x0A, 0x2D, 0xB4, 0x00, 0x00, 0x00, 0x00, 0x49, 0x45, 0x4E, 0x44, 0xAE,
    0x42, 0x60, 0x82,
];

#[tokio::test(flavor = "multi_thread")]
async fn same_text_child_block_does_not_capture_the_ask_attachment() {
    let fixture = Fixture::new("same-text-child");
    std::fs::write(fixture.workspace.join("ask.png"), PNG).expect("attachment on disk");
    let content = "SAME-TEXT-ASK";
    let source = ReadySource::new(content, None);
    let store = open_store(&fixture.root, "same-text-child");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).expect("limits"),
        vec![text("done")],
    ));
    let runner = fixture.runner(
        store.clone(),
        provider.clone(),
        Some(Arc::clone(&source) as Arc<dyn ChildResultSource>),
    );
    let mut request = request_for(&store, "turn:same-text", "submission:same-text", content);
    request.attachments = vec![TurnAttachment {
        kind: AttachmentKind::Image,
        path: "ask.png".to_string(),
        bytes: PNG.len() as u64,
        sha256: Some(pet_kernel::canonical::sha256_digest(PNG)),
    }];
    let report = runner
        .run_turn(request, control())
        .await
        .expect("the turn runs");
    let requests = provider.requests();
    assert_eq!(requests.len(), 1, "{report:?}");
    let same_text: Vec<_> = requests[0]
        .messages
        .iter()
        .filter(|message| message.role == Role::User && message.text == content)
        .collect();
    assert_eq!(
        same_text.len(),
        2,
        "the ask and the same-text child block are both present: {:#?}",
        requests[0].messages
    );
    assert_eq!(
        same_text[0].images.len(),
        1,
        "the attachment belongs to the earlier real user intent: {:#?}",
        requests[0].messages
    );
    assert!(
        same_text[0].images[0].source.ends_with("ask.png"),
        "the ask carries its attachment: {:?}",
        same_text[0].images
    );
    assert!(
        same_text[1].images.is_empty(),
        "the trailing same-text child block must not receive the attachment: {:#?}",
        same_text[1]
    );
    assert!(report.images[0].sent, "{:?}", report.images);
    fixture.cleanup();
}

/// A child that keeps making observable progress and then finishes for real.
///
/// Progress is advanced by the close loop's own reads, not by a clock: every `still_running`
/// call moves the coordinate, so whether the wait resets its idle clock is observable without
/// sleeping for an idle window. The result only becomes available once the sequence settles.
struct ProgressingSource {
    reads: AtomicU64,
    settled: std::sync::atomic::AtomicBool,
}

impl ProgressingSource {
    fn new() -> Arc<Self> {
        Arc::new(ProgressingSource {
            reads: AtomicU64::new(0),
            settled: std::sync::atomic::AtomicBool::new(false),
        })
    }
}

impl ChildResultSource for ProgressingSource {
    fn adopted_for_turn(&self, _scope: &ChildTurnScope) -> Option<ChildAdoption> {
        if !self.settled.load(Ordering::SeqCst) {
            return None;
        }
        Some(ChildAdoption {
            text: "## Results from the subtasks you spawned in this turn\n\n- `task:progress` (revision 1): finished".to_string(),
            refs: vec!["task:progress@1".to_string()],
        })
    }

    fn progress_coordinates(&self, _scope: &ChildTurnScope) -> Option<String> {
        Some(format!(
            "- `task:progress` · running · lastEventSeq {} · resultRevision 0",
            self.reads.load(Ordering::SeqCst)
        ))
    }

    fn accepted(&self, _scope: &ChildTurnScope, _refs: &[String]) {}

    fn still_running(&self, _scope: &ChildTurnScope) -> u64 {
        let read = self.reads.fetch_add(1, Ordering::SeqCst) + 1;
        if read >= 5 {
            self.settled.store(true, Ordering::SeqCst);
            0
        } else {
            1
        }
    }

    fn pending_children(&self, _scope: &ChildTurnScope) -> Vec<ChildPending> {
        if self.settled.load(Ordering::SeqCst) {
            return Vec::new();
        }
        vec![ChildPending {
            task_id: "task:progress".to_string(),
            phase: "running".to_string(),
            last_event_seq: self.reads.load(Ordering::SeqCst),
            result_revision: 0,
        }]
    }
}

/// The async source the progress test uses: every wait is answered by the notification the
/// source just reported, so a progress tick wakes the close loop immediately.
struct ImmediateProgress {
    calls: AtomicU64,
}

impl AsyncInputSource for ImmediateProgress {
    fn wait(
        &self,
        _identity: &Identity,
        selector: AsyncWaitSelector,
        _timeout: std::time::Duration,
        _cancel: CancelToken,
    ) -> BoxFut<'_, AsyncWaitReadiness> {
        self.calls.fetch_add(1, Ordering::SeqCst);
        Box::pin(async move {
            tokio::task::yield_now().await;
            match selector {
                AsyncWaitSelector::Progress => AsyncWaitReadiness::Progress,
                _ => AsyncWaitReadiness::Timeout,
            }
        })
    }
}

/// A source that has already finished when the close loop subscribes to notifications, but not
/// when the loop read its snapshot. Only a wait that subscribes **before** it re-reads the state
/// notices the result without sleeping out the idle window.
struct SubscribeRaceSource {
    subscribed: std::sync::atomic::AtomicBool,
    timeouts: AtomicU64,
    accepted: Mutex<Vec<String>>,
}

impl SubscribeRaceSource {
    fn new() -> Arc<Self> {
        Arc::new(SubscribeRaceSource {
            subscribed: std::sync::atomic::AtomicBool::new(false),
            timeouts: AtomicU64::new(0),
            accepted: Mutex::new(Vec::new()),
        })
    }
}

impl ChildResultSource for SubscribeRaceSource {
    fn adopted_for_turn(&self, _scope: &ChildTurnScope) -> Option<ChildAdoption> {
        if !self.subscribed.load(Ordering::SeqCst) {
            return None;
        }
        Some(ChildAdoption {
            text: "RACE-RESULT the child finished as the close loop subscribed".to_string(),
            refs: vec![RECEIPT.to_string()],
        })
    }

    fn accepted(&self, _scope: &ChildTurnScope, refs: &[String]) {
        self.accepted
            .lock()
            .expect("accepted")
            .extend(refs.iter().cloned());
    }

    fn still_running(&self, _scope: &ChildTurnScope) -> u64 {
        u64::from(!self.subscribed.load(Ordering::SeqCst))
    }

    fn pending_children(&self, _scope: &ChildTurnScope) -> Vec<ChildPending> {
        if self.subscribed.load(Ordering::SeqCst) {
            return Vec::new();
        }
        vec![ChildPending {
            task_id: "task:race".to_string(),
            phase: "running".to_string(),
            last_event_seq: 1,
            result_revision: 0,
        }]
    }
}

/// The fake subscription. Its body runs on the first poll, which is exactly when a real
/// `wait` registers its notification; it then has no notification left to deliver and runs to
/// its own timeout, so a caller that did not re-read the snapshot pays for the whole window.
struct RaceWait(Arc<SubscribeRaceSource>);

impl AsyncInputSource for RaceWait {
    fn wait(
        &self,
        _identity: &Identity,
        _selector: AsyncWaitSelector,
        timeout: std::time::Duration,
        _cancel: CancelToken,
    ) -> BoxFut<'_, AsyncWaitReadiness> {
        let source = Arc::clone(&self.0);
        Box::pin(async move {
            source.subscribed.store(true, Ordering::SeqCst);
            tokio::time::sleep(timeout).await;
            source.timeouts.fetch_add(1, Ordering::SeqCst);
            AsyncWaitReadiness::Timeout
        })
    }
}

/// A source whose child never finishes, and whose shared (session-wide) coordinate block keeps
/// moving because another turn's child is running. The close loop must not treat that as
/// progress of its own must-join child.
struct ForeignProgressSource {
    coordinates: AtomicU64,
}

impl ChildResultSource for ForeignProgressSource {
    fn adopted_for_turn(&self, _scope: &ChildTurnScope) -> Option<ChildAdoption> {
        None
    }

    fn progress_coordinates(&self, _scope: &ChildTurnScope) -> Option<String> {
        let tick = self.coordinates.fetch_add(1, Ordering::SeqCst);
        Some(format!(
            "- `task:old-detached` · running · lastEventSeq {tick} · resultRevision 0"
        ))
    }

    fn accepted(&self, _scope: &ChildTurnScope, _refs: &[String]) {}

    fn still_running(&self, _scope: &ChildTurnScope) -> u64 {
        1
    }

    fn pending_children(&self, _scope: &ChildTurnScope) -> Vec<ChildPending> {
        vec![ChildPending {
            task_id: "task:stuck".to_string(),
            phase: "running".to_string(),
            last_event_seq: 3,
            result_revision: 0,
        }]
    }
}

/// A source that cannot take the wait slot because a model wait already holds it, and whose
/// child never finishes. The close loop must still be interruptible by cancellation.
struct AlreadyWaitingSource {
    called: Mutex<Option<tokio::sync::oneshot::Sender<()>>>,
}

impl ChildResultSource for AlreadyWaitingSource {
    fn adopted_for_turn(&self, _scope: &ChildTurnScope) -> Option<ChildAdoption> {
        None
    }

    fn accepted(&self, _scope: &ChildTurnScope, _refs: &[String]) {}

    fn still_running(&self, _scope: &ChildTurnScope) -> u64 {
        1
    }

    fn pending_children(&self, _scope: &ChildTurnScope) -> Vec<ChildPending> {
        vec![ChildPending {
            task_id: "task:busy".to_string(),
            phase: "running".to_string(),
            last_event_seq: 2,
            result_revision: 0,
        }]
    }
}

impl AsyncInputSource for AlreadyWaitingSource {
    fn wait(
        &self,
        _identity: &Identity,
        _selector: AsyncWaitSelector,
        _timeout: std::time::Duration,
        _cancel: CancelToken,
    ) -> BoxFut<'_, AsyncWaitReadiness> {
        let sender = self.called.lock().expect("called").take();
        Box::pin(async move {
            if let Some(sender) = sender {
                let _ = sender.send(());
            }
            AsyncWaitReadiness::AlreadyWaiting
        })
    }
}

/// A child whose coordinates never move and which never finishes.
struct StuckSource;

impl ChildResultSource for StuckSource {
    fn adopted_for_turn(&self, _scope: &ChildTurnScope) -> Option<ChildAdoption> {
        None
    }

    fn progress_coordinates(&self, _scope: &ChildTurnScope) -> Option<String> {
        Some("- `task:stuck` · running · lastEventSeq 7 · resultRevision 0".to_string())
    }

    fn accepted(&self, _scope: &ChildTurnScope, _refs: &[String]) {}

    fn still_running(&self, _scope: &ChildTurnScope) -> u64 {
        1
    }

    fn pending_children(&self, _scope: &ChildTurnScope) -> Vec<ChildPending> {
        vec![ChildPending {
            task_id: "task:stuck".to_string(),
            phase: "running".to_string(),
            last_event_seq: 7,
            result_revision: 0,
        }]
    }
}

#[tokio::test]
async fn lifecycle_last_child_finishes_during_parent_request() {
    let fixture = Fixture::new("late-stop");
    let source = LateSource::new("late child result");
    let store = open_store(&fixture.root, "late-stop");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).expect("limits"),
        vec![text("premature"), text("incorporated")],
    ));
    let runner = fixture.runner(store.clone(), provider.clone(), Some(source.clone()));
    let request = request_for(&store, "turn:late", "submission:late", "do the work");
    let report = runner.run_turn(request, control()).await.expect("turn");
    assert_eq!(report.answer, "incorporated");
    assert_eq!(source.accepted_refs(), [RECEIPT]);
    assert!(provider.requests()[1]
        .messages
        .iter()
        .any(|m| m.text.contains("late child result")));
    fixture.cleanup();
}

#[tokio::test]
async fn a_late_child_result_invalidates_the_previous_answer_before_a_budget_wrapup() {
    let fixture = Fixture::new("late-budget-wrapup");
    let source = LateSource::new("late child result");
    let store = open_store(&fixture.root, "late-budget-wrapup");
    let target = fixture.workspace.join("result.txt");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).expect("limits"),
        vec![
            text("obsolete draft"),
            write_call(&target.to_string_lossy(), "fixed"),
            write_call(&target.to_string_lossy(), "fixed"),
            text("fresh answer with the child result"),
        ],
    ));
    let runner = fixture.runner_with_options(
        store.clone(),
        provider.clone(),
        Some(source),
        None,
        Some(3),
        None,
    );
    let request = request_for(
        &store,
        "turn:late-budget",
        "submission:late-budget",
        "do the work",
    );
    let report = runner.run_turn(request, control()).await.expect("turn");
    assert_eq!(report.answer, "fresh answer with the child result");
    assert_eq!(provider.requests().len(), 4);
    assert_eq!(std::fs::read_to_string(target).unwrap(), "fixed");
    fixture.cleanup();
}

#[tokio::test]
async fn successful_length_recovery_accepts_the_child_receipt_after_the_durable_answer() {
    let fixture = Fixture::new("length-receipt");
    let source = ReadySource::new("child result for finalization", None);
    let store = open_store(&fixture.root, "length-receipt");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).expect("limits"),
        vec![
            ProviderOutcome {
                finish_reason: FinishReason::Length,
                ..text("partial")
            },
            text(" recovered"),
        ],
    ));
    let runner = fixture.runner(store.clone(), provider, Some(source.clone()));
    let request = request_for(
        &store,
        "turn:length-receipt",
        "submission:length-receipt",
        "do the work",
    );
    let report = runner.run_turn(request, control()).await.expect("turn");
    assert_eq!(report.answer, "partial recovered");
    assert_eq!(source.accepted_refs(), [RECEIPT]);
    fixture.cleanup();
}

#[tokio::test]
async fn successful_budget_wrapup_accepts_the_child_receipt_after_the_durable_answer() {
    let fixture = Fixture::new("wrapup-receipt");
    let source = ReadySource::new("child result for wrap-up", None);
    let store = open_store(&fixture.root, "wrapup-receipt");
    let target = fixture.workspace.join("result.txt");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).expect("limits"),
        vec![
            write_call(&target.to_string_lossy(), "fixed"),
            text("fresh wrap-up"),
        ],
    ));
    let runner = fixture.runner_with_options(
        store.clone(),
        provider,
        Some(source.clone()),
        None,
        Some(1),
        None,
    );
    let request = request_for(
        &store,
        "turn:wrapup-receipt",
        "submission:wrapup-receipt",
        "do the work",
    );
    let report = runner.run_turn(request, control()).await.expect("turn");
    assert_eq!(report.answer, "fresh wrap-up");
    assert_eq!(source.accepted_refs(), [RECEIPT]);
    fixture.cleanup();
}

/// Progress resets the closing wait's idle clock; a child that finishes after several observable
/// steps still lands its result in the parent's next round.
///
/// Progress is driven by the loop's own reads through an async source that answers every wait
/// with the notification it just produced, so the test never sleeps for an idle window and
/// cannot degenerate into "sleep the whole window, then look at the final state".
#[tokio::test(flavor = "multi_thread")]
async fn closing_wait_resets_on_progress_and_folds_the_result() {
    let fixture = Fixture::new("close-progress");
    let source = ProgressingSource::new();
    let store = open_store(&fixture.root, "close-progress");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).expect("limits"),
        vec![text("first answer"), text("second answer")],
    ));
    let runner = fixture
        .runner_with_child_close_idle(
            store.clone(),
            Arc::clone(&provider),
            Some(Arc::clone(&source) as Arc<dyn ChildResultSource>),
            Some(100),
        )
        .with_async_inputs(Arc::new(ImmediateProgress {
            calls: AtomicU64::new(0),
        }));
    let request = request_for(
        &store,
        "turn:progress",
        "submission:progress",
        "do the work",
    );
    let report = runner
        .run_turn(request, control())
        .await
        .expect("the turn runs");

    assert_eq!(
        provider.requests().len(),
        2,
        "the result that landed after the wait triggered another model round: {:?}",
        report.terminal_state
    );
    assert!(
        report.answer.contains("second answer"),
        "the delivered answer is the one written with the child's result in hand: {}",
        report.answer
    );
    assert!(
        source.reads.load(Ordering::SeqCst) >= 5,
        "the wait really observed the sequence's steps"
    );
    assert!(
        !report
            .terminal_event
            .payload
            .to_string()
            .contains("quiescence_pending"),
        "a real close leaves no quiescence_pending note: {}",
        report.terminal_event.payload
    );
    fixture.cleanup();
}

/// The child finishes while the close loop is subscribing: the notification that announces it
/// is already spent by the time the waiter is armed. The wait must re-read the snapshot after
/// subscribing instead of sleeping out the idle window on a notification it has missed.
#[tokio::test(flavor = "multi_thread")]
async fn closing_wait_rechecks_the_snapshot_after_subscribing() {
    let fixture = Fixture::new("close-subscribe-race");
    let source = SubscribeRaceSource::new();
    let store = open_store(&fixture.root, "close-subscribe-race");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).expect("limits"),
        vec![text("first answer"), text("second answer")],
    ));
    let runner = fixture
        .runner_with_child_close_idle(
            store.clone(),
            Arc::clone(&provider),
            Some(Arc::clone(&source) as Arc<dyn ChildResultSource>),
            Some(500),
        )
        .with_async_inputs(Arc::new(RaceWait(Arc::clone(&source))));
    let request = request_for(
        &store,
        "turn:subscribe-race",
        "submission:subscribe-race",
        "do the work",
    );
    let report = runner
        .run_turn(request, control())
        .await
        .expect("the turn runs");

    assert_eq!(
        source.timeouts.load(Ordering::SeqCst),
        0,
        "the close wait did not miss the result that landed as it subscribed"
    );
    assert_eq!(
        provider.requests().len(),
        2,
        "the landed result was folded into a second round: {:?}",
        report.terminal_state
    );
    assert!(
        provider.requests()[1]
            .messages
            .iter()
            .any(|message| message.text.contains("RACE-RESULT")),
        "the second request carries the result"
    );
    assert_eq!(
        source.accepted.lock().expect("accepted").as_slice(),
        [RECEIPT],
        "the answered request counts the result as read"
    );
    fixture.cleanup();
}

/// A close loop that reads the shared coordinate block sees other turns' and detached children
/// move. Those are not this turn's must-join set, so they must not keep resetting the idle
/// clock and stretch the wait to the wall clock.
#[tokio::test(flavor = "multi_thread")]
async fn closing_wait_ignores_coordinates_outside_the_turns_must_join_set() {
    let fixture = Fixture::new("close-foreign-progress");
    let source = Arc::new(ForeignProgressSource {
        coordinates: AtomicU64::new(0),
    });
    let store = open_store(&fixture.root, "close-foreign-progress");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).expect("limits"),
        vec![text("delivered anyway")],
    ));
    let runner = fixture.runner_with_options(
        store.clone(),
        Arc::clone(&provider),
        Some(Arc::clone(&source) as Arc<dyn ChildResultSource>),
        Some(80),
        None,
        Some(2_000),
    );
    let request = request_for(
        &store,
        "turn:foreign-progress",
        "submission:foreign-progress",
        "do the work",
    );
    let started = std::time::Instant::now();
    let report = runner
        .run_turn(request, control())
        .await
        .expect("the turn runs");
    let elapsed = started.elapsed();

    assert!(
        elapsed < std::time::Duration::from_millis(1_000),
        "another turn's coordinates must not keep the wait alive to the wall clock: {elapsed:?}"
    );
    assert_eq!(provider.requests().len(), 1, "one answer was asked for");
    let note = report.terminal_event.payload["pendingItems"]
        .as_array()
        .expect("pendingItems array")
        .iter()
        .filter_map(|item| item.as_str())
        .find(|item| item.contains("quiescence_pending"))
        .expect("the wait ended by idle, not by the wall clock");
    assert!(
        note.contains("task:stuck"),
        "the pending note still names this turn's child: {note}"
    );
    fixture.cleanup();
}

/// A model wait already owns the exclusive wait slot, so the close observation cannot arm the
/// notification source; the fallback sleep still has to end on cancellation instead of running
/// out the idle window.
#[tokio::test(flavor = "multi_thread")]
async fn closing_wait_sleep_is_interruptible_when_the_wait_slot_is_taken() {
    let fixture = Fixture::new("close-already-waiting");
    let (called_tx, called_rx) = tokio::sync::oneshot::channel();
    let source = Arc::new(AlreadyWaitingSource {
        called: Mutex::new(Some(called_tx)),
    });
    let store = open_store(&fixture.root, "close-already-waiting");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).expect("limits"),
        vec![text("delivered anyway")],
    ));
    let runner = fixture
        .runner_with_child_close_idle(
            store.clone(),
            Arc::clone(&provider),
            Some(Arc::clone(&source) as Arc<dyn ChildResultSource>),
            Some(2_000),
        )
        .with_async_inputs(Arc::clone(&source) as Arc<dyn AsyncInputSource>);
    let request = request_for(
        &store,
        "turn:already-waiting",
        "submission:already-waiting",
        "do the work",
    );
    let token = CancelToken::new();
    let cancel = token.clone();
    let watcher = tokio::spawn(async move {
        let _ = called_rx.await;
        cancel.cancel("user_stop", "2026-12-20T00:00:00.000Z");
    });
    let control = TurnControl {
        cancel: token,
        ..control()
    };
    let started = std::time::Instant::now();
    let report = runner
        .run_turn(request, control)
        .await
        .expect("the turn runs");
    let elapsed = started.elapsed();
    watcher.await.expect("the canceller task joins");

    assert_eq!(
        report.terminal_state,
        TerminalState::Cancelled,
        "the cancel ended the turn: {:?}",
        report.reason_codes
    );
    assert!(
        elapsed < std::time::Duration::from_millis(1_000),
        "a taken wait slot must not turn cancellation into an idle-length sleep: {elapsed:?}"
    );
    fixture.cleanup();
}

/// A child that makes no progress past the idle window ends the wait honestly: the delivery
/// still happens, but the terminal and delivery records name the running child as
/// `quiescence_pending`.
#[tokio::test(flavor = "multi_thread")]
async fn closing_wait_timeout_records_quiescence_pending_and_still_delivers() {
    let fixture = Fixture::new("close-stuck");
    let source = Arc::new(StuckSource);
    let store = open_store(&fixture.root, "close-stuck");
    let provider = Arc::new(Scripted::new(
        ModelLimits::declared(131_072, 4_096).expect("limits"),
        vec![text("delivered anyway")],
    ));
    let runner = fixture.runner_with_child_close_idle(
        store.clone(),
        Arc::clone(&provider),
        Some(Arc::clone(&source) as Arc<dyn ChildResultSource>),
        Some(40),
    );
    let request = request_for(&store, "turn:stuck", "submission:stuck", "do the work");
    let started = std::time::Instant::now();
    let report = runner
        .run_turn(request, control())
        .await
        .expect("the turn runs");
    let elapsed = started.elapsed();

    assert!(
        elapsed >= std::time::Duration::from_millis(35),
        "the wait respected the configured idle bound: {elapsed:?}"
    );
    assert_eq!(provider.requests().len(), 1, "one answer was asked for");
    assert!(
        report.answer.contains("delivered anyway"),
        "delivery continues after the timeout: {}",
        report.answer
    );
    let pending_items = report.terminal_event.payload["pendingItems"]
        .as_array()
        .expect("pendingItems array");
    let note = pending_items
        .iter()
        .filter_map(|item| item.as_str())
        .find(|item| item.contains("quiescence_pending"))
        .expect("terminal names quiescence_pending");
    assert!(
        note.contains("task:stuck") && note.contains("lastEventSeq 7"),
        "the pending item names the child and its coordinates: {note}"
    );
    let events = store
        .read_events("session:child-injection", "branch:child-injection", 1, 200)
        .expect("events read");
    let delivery = events
        .iter()
        .find(|event| event.category == Category::Delivery)
        .expect("a delivery record was written");
    assert_eq!(
        delivery.payload["partial"],
        serde_json::json!(true),
        "a delivery with a subtask still running is partial: {}",
        delivery.payload
    );
    let delivery_pending = delivery.payload["pendingItems"]
        .as_array()
        .expect("delivery pendingItems");
    assert!(
        delivery_pending
            .iter()
            .filter_map(|item| item.as_str())
            .any(|item| item.contains("quiescence_pending") && item.contains("task:stuck")),
        "the delivery record carries quiescence_pending too: {}",
        delivery.payload
    );
    fixture.cleanup();
}
