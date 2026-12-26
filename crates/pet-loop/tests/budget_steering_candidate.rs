//! A budget delivery candidate is bound by real-user steering generations.
//!
//! When the last work Stop is in flight and a real user steering correction arrives while a
//! request or token ceiling fires, the stale answer must not be delivered as complete:
//! - a legal wrap-up invalidates the old candidate, admits the correction, and carries it
//!   into the wrap-up request, with the steering receipt drained;
//! - when the wrap-up cannot be sent, the correction is deferred and mirrored into both the
//!   terminal and the delivery pending items with `partial=true`;
//! - machine steering does not invalidate the candidate or mark the delivery partial.

use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

use serde_json::{json, Value};

use pet_kernel::event::{
    Category, EffectClass, ErrorClass, Outcome, RiskLevel, TargetKind, VersionState,
};
use pet_kernel::ports::{
    ApprovalRequirement, BoxFut, CapabilityState, FinishReason, ModelCapabilities, ModelLimits,
    PermissionMode, PreparedCall, Provider, ProviderError, ProviderOutcome, ProviderRequest,
    ProviderSink, RecheckOutcome, Role, Tool, ToolCallDraft, ToolContext, ToolDescriptor,
    ToolError, ToolExecution, Usage,
};
use pet_kernel::ToolTarget;
use pet_kernel::{AcceptOutcome, CancelToken, DedupKey, Identity};
use pet_loop::recovery::SteeringOrigin;
use pet_loop::{
    ApprovalDecision, LoopConfig, NullDisplay, ProcessVerifier, ScriptedBroker, SharedSteering,
    SteeringInput, SteeringReceipt, SteeringStatus, TurnControl, TurnRequest, TurnRunner,
};
use pet_permission::PolicyConfig;
use pet_store::{PendingSteeringSave, Store, StoreOptions};

fn temp_root(label: &str) -> PathBuf {
    static NEXT: AtomicUsize = AtomicUsize::new(0);
    let root = std::env::temp_dir().join(format!(
        "pet-budget-steering-{label}-{}-{}",
        std::process::id(),
        NEXT.fetch_add(1, Ordering::SeqCst)
    ));
    let _ = std::fs::remove_dir_all(&root);
    std::fs::create_dir_all(root.join("workspace")).expect("workspace");
    root
}

fn display(path: &Path) -> String {
    pet_kernel::paths::display_path(path)
}

#[derive(Clone, Copy)]
enum Ceiling {
    Requests,
    Tokens,
}

enum ScriptTurn {
    Tool { name: String, arguments: Value },
    Text(String),
}

struct Injection {
    store: Store,
    steering: Arc<SharedSteering>,
    identity: Identity,
    submission_id: String,
    text: String,
    source_kind: String,
    machine_subtype: Option<String>,
}

impl Injection {
    fn inject(&self) {
        let payload = json!({"text": self.text});
        let dedup = DedupKey::from_identity(&self.identity, &self.submission_id);
        let receipt = match self
            .store
            .accept_submission(
                &dedup,
                &payload,
                &format!("receipt:{}", self.submission_id.replace(':', "-")),
                None,
            )
            .expect("accept steering")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("steering payload conflict"),
        };
        let content_ref = self
            .store
            .put_blob(self.text.as_bytes())
            .expect("steering blob");
        assert!(
            self.steering.reserve_admission(),
            "the queue accepts steering while the last request is in flight"
        );
        let pending = self
            .store
            .save_pending_steering(PendingSteeringSave {
                dedup: dedup.clone(),
                target_turn_id: self.identity.turn_id.clone().expect("turn id is bound"),
                receipt_id: receipt.receipt_id.clone(),
                accepted_at: receipt.accepted_at.clone(),
                payload_digest: receipt.payload_digest.clone(),
                content_ref,
                source_kind: self.source_kind.clone(),
                machine_subtype: self.machine_subtype.clone(),
            })
            .expect("steering pending row");
        let steering_receipt = SteeringReceipt {
            submission_id: self.submission_id.clone(),
            accepted_at: receipt.accepted_at.clone(),
            target_turn_id: Some(pending.target_turn_id.clone()),
            status: SteeringStatus::Accepted,
            reason: None,
        };
        let origin = SteeringOrigin::from_persisted(
            &self.submission_id,
            &self.source_kind,
            self.machine_subtype.as_deref(),
        );
        assert!(
            self.steering.offer_reserved(
                SteeringInput {
                    submission_id: self.submission_id.clone(),
                    receipt,
                    text: self.text.clone(),
                    steering_receipt,
                },
                pending.generation,
                origin,
            ),
            "the queue accepted the reservation"
        );
    }
}

struct CandidateProvider {
    turns: Mutex<std::collections::VecDeque<ScriptTurn>>,
    requests: Mutex<Vec<ProviderRequest>>,
    calls: AtomicUsize,
    inject_on_second: Option<Injection>,
    /// A smaller declared window reported once the two work requests are spent.
    ///
    /// It models a genuinely long context that no longer fits once the correction is admitted:
    /// the work requests negotiated the full window, and the wrap-up — which now carries the
    /// correction — is assembled against a window the base prompt alone already fills, so the
    /// request is refused before it leaves the harness.
    second_phase_limits: Option<ModelLimits>,
}

impl CandidateProvider {
    fn new_phased(
        turns: Vec<ScriptTurn>,
        injection: Option<Injection>,
        second_phase_limits: Option<ModelLimits>,
    ) -> Arc<CandidateProvider> {
        Arc::new(CandidateProvider {
            turns: Mutex::new(turns.into()),
            requests: Mutex::new(Vec::new()),
            calls: AtomicUsize::new(0),
            inject_on_second: injection,
            second_phase_limits,
        })
    }

    fn call_count(&self) -> usize {
        self.calls.load(Ordering::SeqCst)
    }

    fn requests(&self) -> Vec<ProviderRequest> {
        self.requests.lock().expect("requests").clone()
    }
}

impl Provider for CandidateProvider {
    fn provider_id(&self) -> &str {
        "provider:budget-steering"
    }

    fn default_model_id(&self) -> &str {
        "budget-steering-model"
    }

    fn model_limits(&self) -> Option<ModelLimits> {
        if let Some(limits) = self.second_phase_limits {
            if self.calls.load(Ordering::SeqCst) >= 2 {
                return Some(limits);
            }
        }
        Some(ModelLimits::declared(131_072, 4_096).expect("limits"))
    }

    fn model_capabilities(&self) -> Option<ModelCapabilities> {
        let limits = self.model_limits().expect("limits");
        Some(ModelCapabilities::declared(
            limits,
            CapabilityState::Unsupported,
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
        let call = self.calls.fetch_add(1, Ordering::SeqCst) + 1;
        self.requests.lock().expect("requests").push(request);
        Box::pin(async move {
            if call == 2 {
                if let Some(injection) = self.inject_on_second.as_ref() {
                    injection.inject();
                }
            }
            let turn = self
                .turns
                .lock()
                .expect("script")
                .pop_front()
                .expect("the script answers every request");
            let mut tool_calls = Vec::new();
            let text = match turn {
                ScriptTurn::Tool { name, arguments } => {
                    let draft = ToolCallDraft {
                        call_index: 0,
                        tool_name: name,
                        arguments,
                    };
                    sink.on_tool_call(draft.clone());
                    tool_calls.push(draft);
                    String::new()
                }
                ScriptTurn::Text(text) => {
                    sink.on_text(&text);
                    text
                }
            };
            let usage = Usage::reported(10, 10);
            sink.on_usage(usage.clone());
            Ok(ProviderOutcome {
                finish_reason: if tool_calls.is_empty() {
                    FinishReason::Stop
                } else {
                    FinishReason::ToolUse
                },
                usage,
                text,
                reasoning: String::new(),
                tool_calls,
                attempts: 1,
            })
        })
    }
}

struct UnknownTool;

impl Tool for UnknownTool {
    fn descriptor(&self) -> ToolDescriptor {
        ToolDescriptor {
            name: "test.unknown".to_string(),
            implementation_version: "1".to_string(),
            effect_class: EffectClass::Read,
            risk_level: RiskLevel::Low,
            read_only: true,
            concurrent_safe: true,
            timeout_ms: 5_000,
            max_output_bytes: 4_096,
            approval_requirement: ApprovalRequirement::None,
            description: "an operation whose outcome cannot be confirmed".to_string(),
            parameters: json!({"type": "object"}),
        }
    }

    fn prepare(&self, arguments: &Value, ctx: &ToolContext) -> Result<PreparedCall, ToolError> {
        let operation_id = ctx
            .identity
            .operation_id
            .clone()
            .ok_or_else(|| ToolError::invalid_input("operation id is bound"))?;
        Ok(PreparedCall {
            operation_id,
            tool_name: "test.unknown".to_string(),
            tool_implementation_version: "1".to_string(),
            arguments: arguments.clone(),
            arguments_digest: pet_kernel::canonical::payload_digest(arguments)
                .map_err(|error| ToolError::invalid_input(error.to_string()))?,
            target: ToolTarget {
                target_kind: TargetKind::Unknown,
                normalized_target: Some("probe:unknown".to_string()),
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
        Box::pin(async move {
            ToolExecution {
                outcome: Outcome::OutcomeUnknown,
                summary: "the tool's effect cannot be confirmed".to_string(),
                output: None,
                output_digest: None,
                exit_code: None,
                error_class: Some(ErrorClass::Unknown),
                truncated: false,
                execution_quiescent: false,
                side_effect_started: true,
                details: None,
            }
        })
    }
}

fn verification_for(file: &Path, expected: &str) -> pet_kernel::VerifySpec {
    let display_file = display(file);
    let command = if cfg!(windows) {
        vec![
            "cmd".to_string(),
            "/c".to_string(),
            "type".to_string(),
            pet_kernel::paths::native_path(&display_file),
        ]
    } else {
        vec![
            "cat".to_string(),
            pet_kernel::paths::native_path(&display_file),
        ]
    };
    pet_kernel::VerifySpec {
        mode: pet_kernel::VerifyMode::Command,
        command,
        cwd: file.parent().expect("parent").to_path_buf(),
        expect_exit_code: 0,
        expect_file: Some(file.to_path_buf()),
        expect_digest: Some(pet_kernel::canonical::sha256_digest(expected.as_bytes())),
        artifacts: Vec::new(),
    }
}

struct OutcomeFacts {
    report: pet_loop::TurnReport,
    events: Vec<pet_kernel::event::EventEnvelope>,
}

fn event_by_category(
    events: &[pet_kernel::event::EventEnvelope],
    category: Category,
) -> &pet_kernel::event::EventEnvelope {
    events
        .iter()
        .find(|event| event.category == category)
        .unwrap_or_else(|| panic!("{category:?} event missing"))
}

fn pending_strings(payload: &Value) -> Vec<String> {
    payload
        .get("pendingItems")
        .and_then(Value::as_array)
        .map(|items| {
            items
                .iter()
                .filter_map(Value::as_str)
                .map(str::to_string)
                .collect()
        })
        .unwrap_or_default()
}

fn steering_statuses(events: &[pet_kernel::event::EventEnvelope], submission: &str) -> Vec<String> {
    events
        .iter()
        .filter(|event| event.category == Category::SteeringReceipt)
        .filter(|event| event.payload["submissionId"] == submission)
        .filter_map(|event| event.payload["status"].as_str().map(str::to_string))
        .collect()
}

fn injection(
    store: &Store,
    identity: &Identity,
    submission: &str,
    text: &str,
    machine: bool,
) -> Injection {
    Injection {
        store: store.clone(),
        steering: Arc::new(SharedSteering::new()),
        identity: identity.clone(),
        submission_id: submission.to_string(),
        text: text.to_string(),
        source_kind: if machine { "integration" } else { "ui" }.to_string(),
        machine_subtype: machine.then(|| "checkpoint".to_string()),
    }
}

/// One reusable fact bundle for the matrix: the final request carries the correction.
async fn assert_wrap_up_carries_correction(label: &str, ceiling: Ceiling, verification: bool) {
    let root = temp_root(label);
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:budget-steering",
        "instance:budget-steering",
        1,
    ))
    .expect("store opens");
    let turn_id = format!("turn:{label}");
    let identity = Identity::new(
        "profile:budget-steering",
        "instance:budget-steering",
        1,
        "backend:local-harness",
        "session:budget-steering",
        "branch:main",
    )
    .with_turn(&turn_id);
    let injection = injection(
        &store,
        &identity,
        "submission:user-correction",
        "change the report wording",
        false,
    );
    let runner = BudgetRunner {
        root: root.clone(),
        store: store.clone(),
        identity,
        label,
        ceiling,
        verification,
        injection: Some(injection),
        unknown_first_tool: false,
        second_phase_limits: None,
    };
    let (facts, provider) = runner.run().await;
    assert_eq!(
        provider.call_count(),
        3,
        "two work requests plus one wrap-up"
    );
    assert_eq!(facts.report.model_calls, 3);
    let requests = provider.requests();
    let wrap_up = requests.last().expect("wrap-up request");
    assert!(wrap_up.tools.is_empty(), "the wrap-up carries no tools");
    assert!(
        wrap_up.messages.iter().any(|message| {
            message.role == Role::User && message.text.contains("change the report wording")
        }),
        "the wrap-up request carries the user correction: {:?}",
        wrap_up.messages
    );
    assert_eq!(
        facts.report.answer,
        "corrected answer after the user steering"
    );
    assert_eq!(
        steering_statuses(&facts.events, "submission:user-correction"),
        vec!["accepted", "drained"],
        "the correction was replayed, not deferred"
    );
    let delivery = event_by_category(&facts.events, Category::Delivery);
    let terminal = event_by_category(&facts.events, Category::TurnTerminal);
    let delivery_pending = pending_strings(&delivery.payload);
    let terminal_pending = pending_strings(&terminal.payload);
    assert!(
        delivery_pending
            .iter()
            .chain(terminal_pending.iter())
            .all(|item| !item.contains("user-correction")),
        "no deferred steering note survives: {delivery_pending:?} / {terminal_pending:?}"
    );
    if verification {
        assert_eq!(
            facts.report.terminal_state,
            pet_kernel::event::TerminalState::Completed
        );
        assert_eq!(
            facts.report.verification_verdict,
            Some(pet_kernel::event::Verdict::Verified)
        );
        assert_eq!(delivery.payload["partial"], false, "{}", delivery.payload);
        assert!(delivery_pending.is_empty(), "{delivery_pending:?}");
        assert!(terminal_pending.is_empty(), "{terminal_pending:?}");
    } else {
        assert_eq!(
            facts.report.terminal_state,
            pet_kernel::event::TerminalState::BudgetExhausted
        );
        assert_eq!(delivery.payload["partial"], true, "{}", delivery.payload);
        assert!(
            delivery_pending.iter().any(|item| item.contains("draft")),
            "an unverified budget delivery says it is a draft: {delivery_pending:?}"
        );
    }
    let _ = root;
}

#[tokio::test(flavor = "multi_thread")]
async fn request_ceiling_wrap_up_carries_correction_with_verification() {
    assert_wrap_up_carries_correction("req-verified", Ceiling::Requests, true).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn request_ceiling_wrap_up_carries_correction_without_verification() {
    assert_wrap_up_carries_correction("req-unverified", Ceiling::Requests, false).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn token_ceiling_wrap_up_carries_correction_with_verification() {
    assert_wrap_up_carries_correction("tok-verified", Ceiling::Tokens, true).await;
}

#[tokio::test(flavor = "multi_thread")]
async fn token_ceiling_wrap_up_carries_correction_without_verification() {
    assert_wrap_up_carries_correction("tok-unverified", Ceiling::Tokens, false).await;
}

struct BudgetRunner<'a> {
    root: PathBuf,
    store: Store,
    identity: Identity,
    label: &'a str,
    ceiling: Ceiling,
    verification: bool,
    injection: Option<Injection>,
    unknown_first_tool: bool,
    second_phase_limits: Option<ModelLimits>,
}

impl<'a> BudgetRunner<'a> {
    async fn run(self) -> (OutcomeFacts, Arc<CandidateProvider>) {
        let workspace = self.root.join("workspace");
        let file = workspace.join("report.txt");
        let steer = Arc::new(SharedSteering::new());
        let injection = self.injection.map(|mut injection| {
            injection.steering = Arc::clone(&steer);
            injection
        });
        let first_tool = if self.unknown_first_tool {
            ScriptTurn::Tool {
                name: "test.unknown".to_string(),
                arguments: json!({}),
            }
        } else {
            ScriptTurn::Tool {
                name: "fs.write".to_string(),
                arguments: json!({
                    "path": display(&file),
                    "content": "corrected work body",
                }),
            }
        };
        let turns = if self.unknown_first_tool {
            vec![
                first_tool,
                ScriptTurn::Text("stale answer before the correction".to_string()),
            ]
        } else {
            vec![
                first_tool,
                ScriptTurn::Text("stale answer before the correction".to_string()),
                ScriptTurn::Text("corrected answer after the user steering".to_string()),
            ]
        };
        let provider = CandidateProvider::new_phased(turns, injection, self.second_phase_limits);
        let mut config = LoopConfig {
            provider_id: "provider:budget-steering".to_string(),
            model_id: "budget-steering-model".to_string(),
            mode: PermissionMode::Interactive,
            interactive: true,
            ui_available: true,
            ..LoopConfig::default()
        };
        config.budget.max_tokens = match self.ceiling {
            Ceiling::Tokens => Some(35),
            Ceiling::Requests => None,
        };
        config.budget.max_model_requests = match self.ceiling {
            Ceiling::Requests => Some(2),
            Ceiling::Tokens => Some(10),
        };
        config.budget.max_wall_clock_ms = 600_000;
        config.wall_clock_explicit = true;
        let mut tools = pet_tools::registry(&workspace);
        if self.unknown_first_tool {
            tools.register(Arc::new(UnknownTool));
        }
        let mut policy = PolicyConfig::for_workspace(&display(&workspace), 1)
            .journal_root(&display(&self.root.join("store")));
        if self.unknown_first_tool {
            policy.allowed_tools.push("test.unknown".to_string());
        }
        let runner = TurnRunner::new(
            self.store.clone(),
            Arc::clone(&provider) as Arc<dyn Provider>,
            tools,
            policy,
            Arc::new(ProcessVerifier::new()),
            config,
        );
        let text = "write the report";
        let payload = json!({"text": text});
        let dedup = DedupKey::from_identity(&self.identity, "submission:budget-steering");
        let receipt = match self
            .store
            .accept_submission(&dedup, &payload, "receipt:budget-steering", None)
            .expect("accept")
        {
            AcceptOutcome::New(receipt) | AcceptOutcome::Duplicate(receipt) => receipt,
            AcceptOutcome::Conflict { .. } => panic!("conflict"),
        };
        let request = TurnRequest {
            identity: self.identity.clone(),
            submission_id: "submission:budget-steering".to_string(),
            receipt,
            payload_digest: pet_kernel::canonical::payload_digest(&payload).expect("digest"),
            intent_kind: pet_kernel::IntentKind::UserMessage,
            source_kind: None,
            host_system: None,
            content: text.to_string(),
            verification: self
                .verification
                .then(|| verification_for(&file, "corrected work body")),
            attachments: Vec::new(),
        };
        let control = TurnControl {
            cancel: CancelToken::new(),
            display: Arc::new(NullDisplay),
            approvals: Arc::new(ScriptedBroker::new(ApprovalDecision::Allow)),
            steering: steer,
        };
        let report = runner.run_turn(request, control).await.expect("turn ends");
        let events = self
            .store
            .read_all_events(&self.identity.session_id, &self.identity.branch_id)
            .expect("events");
        let _ = self.label;
        (OutcomeFacts { report, events }, provider)
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn machine_steering_does_not_invalidate_the_candidate_or_make_delivery_partial() {
    let root = temp_root("machine");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:budget-steering",
        "instance:budget-steering",
        1,
    ))
    .expect("store opens");
    let identity = Identity::new(
        "profile:budget-steering",
        "instance:budget-steering",
        1,
        "backend:local-harness",
        "session:budget-steering",
        "branch:main",
    )
    .with_turn("turn:machine");
    let injection = injection(
        &store,
        &identity,
        "submission:checkpoint-g1",
        "machine checkpoint note",
        true,
    );
    let runner = BudgetRunner {
        root: root.clone(),
        store: store.clone(),
        identity,
        label: "machine",
        ceiling: Ceiling::Requests,
        verification: true,
        injection: Some(injection),
        unknown_first_tool: false,
        second_phase_limits: None,
    };
    let (facts, provider) = runner.run().await;
    assert_eq!(provider.call_count(), 2, "machine steering buys no wrap-up");
    assert!(
        provider
            .requests()
            .iter()
            .all(|request| !format!("{:?}", request).contains("machine checkpoint note")),
        "machine steering is not replayed in a model request"
    );
    assert_eq!(facts.report.answer, "stale answer before the correction");
    assert_eq!(
        facts.report.terminal_state,
        pet_kernel::event::TerminalState::Completed
    );
    let delivery = event_by_category(&facts.events, Category::Delivery);
    assert_eq!(delivery.payload["partial"], false, "{}", delivery.payload);
    let terminal = event_by_category(&facts.events, Category::TurnTerminal);
    assert!(
        pending_strings(&delivery.payload)
            .iter()
            .chain(pending_strings(&terminal.payload).iter())
            .all(|item| !item.contains("submission:checkpoint-g1")),
        "a machine continuation is not a deferred user correction"
    );
    let _ = root;
}

#[tokio::test(flavor = "multi_thread")]
async fn deferred_only_user_steering_is_mirrored_into_delivery_pending_and_partial() {
    let root = temp_root("deferred");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:budget-steering",
        "instance:budget-steering",
        1,
    ))
    .expect("store opens");
    let identity = Identity::new(
        "profile:budget-steering",
        "instance:budget-steering",
        1,
        "backend:local-harness",
        "session:budget-steering",
        "branch:main",
    )
    .with_turn("turn:deferred");
    let injection = injection(
        &store,
        &identity,
        "submission:user-correction",
        "change the report wording",
        false,
    );
    let runner = BudgetRunner {
        root: root.clone(),
        store: store.clone(),
        identity,
        label: "deferred",
        ceiling: Ceiling::Tokens,
        verification: false,
        injection: Some(injection),
        unknown_first_tool: true,
        second_phase_limits: None,
    };
    let (facts, provider) = runner.run().await;
    assert_eq!(
        provider.call_count(),
        2,
        "an unknown side effect forbids wrap-up"
    );
    assert_eq!(facts.report.answer, "stale answer before the correction");
    assert_eq!(
        steering_statuses(&facts.events, "submission:user-correction"),
        vec!["accepted", "deferred"]
    );
    let delivery = event_by_category(&facts.events, Category::Delivery);
    let delivery_pending = pending_strings(&delivery.payload);
    let terminal = event_by_category(&facts.events, Category::TurnTerminal);
    let terminal_pending = pending_strings(&terminal.payload);
    assert_eq!(delivery.payload["partial"], true, "{}", delivery.payload);
    assert!(
        delivery_pending
            .iter()
            .any(|item| item.contains("submission:user-correction")),
        "the deferred correction is named in the delivery: {delivery_pending:?}"
    );
    assert!(
        terminal_pending
            .iter()
            .any(|item| item.contains("submission:user-correction")),
        "the deferred correction is named in the terminal: {terminal_pending:?}"
    );
    assert_eq!(
        delivery_pending
            .iter()
            .filter(|item| item.contains("submission:user-correction"))
            .count(),
        1,
        "the deferred note appears once in the delivery: {delivery_pending:?}"
    );
    let _ = root;
}

/// V2: an admitted correction is not reported as model-processed when the wrap-up that would
/// have carried it is never sent.
///
/// The trigger is a real long context: the correction that arrives while the last work Stop is
/// in flight is itself far larger than the model's window, so once its intent is admitted the
/// wrap-up's own assembly can no longer fit — the request is refused before it leaves the
/// harness. `wrap_up_can_send` still passes (it is only an eligibility check), so the correction
/// is admitted. The bug this guards: admitting it must not settle it `drained`. Because no
/// request carrying it was sent, it must rest `deferred` — named in both the terminal and the
/// delivery as a partial pending item — and survive in the branch for the next turn.
#[tokio::test(flavor = "multi_thread")]
async fn wrap_up_not_sent_after_admission_defers_correction_instead_of_draining_it() {
    let root = temp_root("wrap-up-overflow");
    let store = Store::open(StoreOptions::new(
        root.join("store"),
        "profile:budget-steering",
        "instance:budget-steering",
        1,
    ))
    .expect("store opens");
    let identity = Identity::new(
        "profile:budget-steering",
        "instance:budget-steering",
        1,
        "backend:local-harness",
        "session:budget-steering",
        "branch:main",
    )
    .with_turn("turn:wrap-up-overflow");
    // A genuinely long correction: far more text than the wrap-up's (smaller) declared window can
    // carry, so admitting it guarantees the wrap-up assembly cannot fit — the request is refused
    // before it leaves the harness. The two work requests negotiated the full window and fit.
    let huge_correction = "change the report wording ".repeat(2_000);
    let injection = injection(
        &store,
        &identity,
        "submission:user-correction",
        &huge_correction,
        false,
    );
    let runner = BudgetRunner {
        root: root.clone(),
        store: store.clone(),
        identity: identity.clone(),
        label: "wrap-up-overflow",
        ceiling: Ceiling::Requests,
        verification: false,
        injection: Some(injection),
        unknown_first_tool: false,
        second_phase_limits: Some(ModelLimits::declared(1_024, 512).expect("tiny wrap-up window")),
    };
    let (facts, provider) = runner.run().await;

    // The wrap-up request was never sent: only the two work requests ran.
    assert_eq!(
        provider.call_count(),
        2,
        "the wrap-up request was refused before it left the harness"
    );
    assert_eq!(facts.report.model_calls, 2);

    // Receipt: the correction is deferred, never drained. It was not shown to the model.
    assert_eq!(
        steering_statuses(&facts.events, "submission:user-correction"),
        vec!["accepted", "deferred"],
        "an unsent correction must not be marked drained"
    );

    // Terminal + delivery: the correction is named as a pending, partial item in both.
    let delivery = event_by_category(&facts.events, Category::Delivery);
    let terminal = event_by_category(&facts.events, Category::TurnTerminal);
    let delivery_pending = pending_strings(&delivery.payload);
    let terminal_pending = pending_strings(&terminal.payload);
    assert_eq!(delivery.payload["partial"], true, "{}", delivery.payload);
    assert!(
        delivery_pending
            .iter()
            .any(|item| item.contains("submission:user-correction")),
        "the deferred correction is named in the delivery: {delivery_pending:?}"
    );
    assert!(
        terminal_pending
            .iter()
            .any(|item| item.contains("submission:user-correction")),
        "the deferred correction is named in the terminal: {terminal_pending:?}"
    );

    // The durable pending row is deferred (saved for the next turn), not drained.
    let dedup = DedupKey::from_identity(&identity, "submission:user-correction");
    let row = store
        .pending_steering(&dedup)
        .expect("pending lookup")
        .expect("the correction row exists");
    assert_eq!(
        row.state,
        pet_store::PENDING_STEERING_DEFERRED,
        "the pending row is deferred, not drained"
    );

    // Next turn: the correction survives in the committed branch, so a subsequent request on
    // this branch still carries it even though this turn could not.
    let history = store
        .canonical_history(&identity.session_id, &identity.branch_id, 4_000)
        .expect("history");
    assert!(
        history.events.iter().any(|event| {
            event.category == Category::UserIntent
                && event.payload["submissionId"] == "submission:user-correction"
        }),
        "the correction intent is still in the branch for the next turn"
    );
    let _ = root;
}
